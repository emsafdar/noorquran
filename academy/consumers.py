"""Realtime classroom: video-call signaling + chat + whiteboard sync.

Connect to: ws(s)://HOST/ws/class/<room>/
Authenticate with the API token as a WebSocket subprotocol: `nq-<40 hex chars>`.
This keeps the token out of URLs/proxy logs. A room id alone is not a credential:
the token user must belong to the lesson and the lesson must be open.

Set REDIS_URL to a hosted Redis instance so group broadcasts reach every
server instance. Roster presence below is held in each process.
"""
import json
import re
import secrets

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from rest_framework.authtoken.models import Token

from .access import (lesson_for_room, role_for_room, user_can_join_lesson,
                    parent_observer_student_uid)

# room_group -> {channel_name: {clientId, name, role}}
ROOMS = {}

TOKEN_SUBPROTOCOL = re.compile(r"^nq-([0-9a-fA-F]{40})$")
CLOSE_UNAUTHENTICATED = 4401
CLOSE_FORBIDDEN = 4403
CLOSE_NO_LESSON = 4404


def _offered_token(scope):
    """Return (token_key, subprotocol_to_accept) from the handshake.

    Tokens are only accepted as a subprotocol. URLs are logged by proxies, so
    a `?token=` login must never work.
    """
    for value in scope.get("subprotocols", []) or []:
        match = TOKEN_SUBPROTOCOL.match(str(value))
        if match:
            return match.group(1).lower(), str(value)
    return None, None


@database_sync_to_async
def _user_from_token(key):
    if not key:
        return None
    try:
        token = Token.objects.select_related("user").get(key=key)
    except Token.DoesNotExist:
        return None
    return token.user if token.user.is_active else None


@database_sync_to_async
def _session_user(user):
    if user and getattr(user, "is_authenticated", False) and getattr(user, "is_active", False):
        return user
    return None


class ClassroomConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        self.room = self.scope["url_route"]["kwargs"]["room"][:64]
        key, subprotocol = _offered_token(self.scope)
        user = await _user_from_token(key)
        if user is None:
            user = await _session_user(self.scope.get("user"))
        if user is None:
            await self.close(code=CLOSE_UNAUTHENTICATED)
            return

        lesson = await database_sync_to_async(lesson_for_room)(self.room)
        if lesson is None:
            await self.close(code=CLOSE_NO_LESSON)
            return
        if not await database_sync_to_async(user_can_join_lesson)(user, lesson):
            await self.close(code=CLOSE_FORBIDDEN)
            return

        self.user = user
        self.lesson = lesson
        # Never take identity, role or display name from the client.
        self.server_role = role_for_room(user)
        self.server_name = (user.name or "Student")[:60]
        self.client_id = secrets.token_urlsafe(18)[:32]
        self.group = "class_%s" % "".join(
            c if (c.isalnum() or c in "-_") else "_" for c in self.room
        )
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept(subprotocol=subprotocol)

    async def disconnect(self, close_code):
        group = getattr(self, "group", None)
        if not group:
            return
        info = ROOMS.get(group, {}).pop(self.channel_name, None)
        await self.channel_layer.group_discard(group, self.channel_name)
        if info:
            await self.channel_layer.group_send(
                group,
                {"type": "room.event", "event": "leave",
                 "room": self.room, "clientId": info.get("clientId"),
                 "name": info.get("name"), "role": info.get("role")},
            )
        if not ROOMS.get(group):
            ROOMS.pop(group, None)

    async def receive_json(self, content):
        if not isinstance(content, dict):
            return
        kind = str(content.get("t", ""))[:16]
        if kind not in ("signal", "chat", "sync", "join", "leave"):
            return
        if kind == "join":
            members_for_room = ROOMS.setdefault(self.group, {})
            existing = members_for_room.get(self.channel_name)
            info = existing or {"clientId": self.client_id,
                                 "name": self.server_name,
                                 "role": self.server_role,
                                 "userId": self.user.id,
                                 "accountRole": self.user.role}
            if self.user.role == "parent":
                selected_code = str(content.get("studentId") or "")[:64]
                selected_uid = await database_sync_to_async(parent_observer_student_uid)(
                    self.user, self.lesson, selected_code)
                if not selected_uid:
                    await self.send_json({"kind": "error",
                                          "error": "child_not_in_class",
                                          "message": "Select your own child who is enrolled in this class."})
                    return
                info["selectedStudentUid"] = selected_uid
            members_for_room[self.channel_name] = info
            members = [{"id": v["clientId"], "name": v["name"], "role": v["role"]}
                       for v in members_for_room.values() if v.get("clientId")]
            await self.send_json({"kind": "roster", "room": self.room,
                                  "you": self.client_id, "members": members})
            if not existing:
                await self.channel_layer.group_send(
                    self.group,
                    {"type": "room.event", "event": "join", "room": self.room,
                     "clientId": info["clientId"], "name": info["name"],
                     "role": info["role"], "sender": self.channel_name},
                )
            return
        # Parent/admin observers are receive-only. They may return WebRTC
        # answers and ICE candidates so teacher/student video can reach them,
        # but they cannot initiate offers, chat, sync, or classroom controls.
        is_observer = self.server_role == "observer" or self.user.role in ("parent", "admin") or self.user.is_staff
        if is_observer and kind in ("sync", "chat"):
            return
        if kind == "signal":
            payload = content.get("payload")
            if not isinstance(payload, dict) or payload.get("type") not in (
                    "offer", "answer", "candidate"):
                return
            target = str(content.get("to") or "")[:32]
            target_info = next(
                (v for v in ROOMS.get(self.group, {}).values()
                 if v.get("clientId") == target), None
            )
            if not target_info:
                return
            if (target_info.get("accountRole") == "parent" and
                    self.user.role == "student" and
                    target_info.get("selectedStudentUid") != self.user.id):
                # In a group class, a parent receives only the teacher and
                # their selected child's video stream.
                return
            if is_observer and (
                    payload.get("type") not in ("answer", "candidate") or
                    target_info.get("role") not in ("teacher", "student")):
                return
        if kind == "leave":
            info = ROOMS.get(self.group, {}).pop(self.channel_name, None)
            if info:
                await self.channel_layer.group_send(
                    self.group,
                    {"type": "room.event", "event": "leave", "room": self.room,
                     "clientId": info.get("clientId"),
                     "name": info.get("name"), "role": info.get("role")},
                )
            if not ROOMS.get(self.group):
                ROOMS.pop(self.group, None)
            return
        # Only a connection that has joined the room may send classroom data.
        if self.channel_name not in ROOMS.get(self.group, {}):
            return
        data = dict(content)
        # Client-supplied sender IDs/names/roles are untrusted. Bind all
        # relayed messages to the authenticated connection identity.
        data["from"] = self.client_id
        data["fromId"] = self.client_id
        data["fromName"] = self.server_name
        data["role"] = self.server_role
        data["room"] = self.room
        if len(json.dumps(data, separators=(",", ":"))) > 65536:
            return
        if kind == "chat":
            data["text"] = str(data.get("text") or "")[:2000]
            if not data["text"]:
                return
        elif kind == "signal":
            payload = data.get("payload")
            if not isinstance(payload, dict) or payload.get("type") not in (
                    "offer", "answer", "candidate"):
                return
            data["to"] = str(data.get("to") or "")[:32]
            if not data["to"]:
                return
        await self.channel_layer.group_send(
            self.group, {"type": "room.event", "event": kind, "room": self.room,
                         "data": data, "sender": self.channel_name}
        )

    async def class_ended(self, event):
        """Scheduled end closes every connected participant, without a teacher click."""
        await self.send_json({"kind": "class_ended",
                              "lessonId": event.get("lessonId")})
        await self.close()

    async def room_event(self, event):
        if event.get("sender") == self.channel_name:
            return
        ev = event.get("event")
        if ev in ("join", "leave"):
            await self.send_json({"kind": "presence", "event": ev,
                                  "room": event.get("room"),
                                  "clientId": event.get("clientId"),
                                  "name": event.get("name"),
                                  "role": event.get("role")})
        else:
            if ev == "sync" and self.user.role == "parent":
                members = ROOMS.get(self.group, {})
                sender_info = members.get(event.get("sender"))
                observer_info = members.get(self.channel_name, {})
                selected_uid = observer_info.get("selectedStudentUid")
                sender_is_teacher = bool(sender_info and sender_info.get("accountRole") == "teacher")
                sender_is_selected_child = bool(
                    sender_info and sender_info.get("accountRole") == "student"
                    and selected_uid and str(sender_info.get("userId")) == str(selected_uid)
                )
                # Parents see the teacher's pointer and only the child they selected
                # in a group lesson, never another student's reading position.
                if not (sender_is_teacher or sender_is_selected_child):
                    return
            msg = {"kind": ev}
            msg.update(event.get("data") or {})
            await self.send_json(msg)


class NotifyConsumer(AsyncJsonWebsocketConsumer):
    """Live notification bell. Token comes from the `nq-<token>` subprotocol."""

    async def connect(self):
        key, subprotocol = _offered_token(self.scope)
        user = await _user_from_token(key)
        if user is None:
            user = await _session_user(self.scope.get("user"))
        if user is None:
            await self.close(code=CLOSE_UNAUTHENTICATED)
            return
        self.group = "user_%d" % user.id
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept(subprotocol=subprotocol)

    async def disconnect(self, close_code):
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def notify(self, event):
        await self.send_json({"kind": "notification", "id": event.get("id"),
                              "nkind": event.get("kind"), "text": event.get("text")})
