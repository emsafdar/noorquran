"""Realtime classroom: video-call signaling + chat + whiteboard sync.

Connect to: ws(s)://HOST/ws/class/<room>/
Messages are JSON: {"t": "signal"|"chat"|"sync"|"join"|"leave", ...}
They are relayed to everyone else in the same room group.

Set REDIS_URL to a hosted Redis instance (e.g. Vercel Marketplace Redis) so
group broadcasts reach every server instance. Roster presence below is held in
each process; clients should refresh it on reconnect.
"""
from channels.generic.websocket import AsyncJsonWebsocketConsumer

# room_group -> {channel_name: {clientId, name, role}}
ROOMS = {}


class ClassroomConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        self.room = self.scope["url_route"]["kwargs"]["room"][:64]
        self.group = "class_%s" % "".join(
            c if (c.isalnum() or c in "-_") else "_" for c in self.room
        )
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        info = ROOMS.get(self.group, {}).pop(self.channel_name, None)
        await self.channel_layer.group_discard(self.group, self.channel_name)
        if info:
            await self.channel_layer.group_send(
                self.group,
                {"type": "room.event", "event": "leave",
                 "room": self.room, "clientId": info.get("clientId"),
                 "name": info.get("name"), "role": info.get("role")},
            )

    async def receive_json(self, content):
        kind = str(content.get("t", ""))[:16]
        if kind not in ("signal", "chat", "sync", "join", "leave"):
            return
        if kind == "join":
            info = {"clientId": str(content.get("clientId", ""))[:32],
                    "name": str(content.get("name", "Guest"))[:60],
                    "role": str(content.get("role", ""))[:16]}
            ROOMS.setdefault(self.group, {})[self.channel_name] = info
            members = [{"id": v["clientId"], "name": v["name"], "role": v["role"]}
                       for v in ROOMS[self.group].values() if v.get("clientId")]
            await self.send_json({"kind": "roster", "room": self.room,
                                  "you": info["clientId"], "members": members})
            await self.channel_layer.group_send(
                self.group,
                {"type": "room.event", "event": "join", "room": self.room,
                 "clientId": info["clientId"], "name": info["name"],
                 "role": info["role"], "sender": self.channel_name},
            )
            return
        if kind == "leave":
            info = ROOMS.get(self.group, {}).pop(self.channel_name, None)
            await self.channel_layer.group_send(
                self.group,
                {"type": "room.event", "event": "leave", "room": self.room,
                 "clientId": (info or {}).get("clientId"),
                 "name": (info or {}).get("name"),
                 "role": (info or {}).get("role")},
            )
            return
        await self.channel_layer.group_send(
            self.group, {"type": "room.event", "event": kind, "room": self.room,
                         "data": content, "sender": self.channel_name}
        )

    async def room_event(self, event):
        if event.get("sender") == self.channel_name and event.get("event") != "join":
            return
        ev = event.get("event")
        if ev in ("join", "leave"):
            await self.send_json({"kind": "presence", "event": ev,
                                  "room": event.get("room"),
                                  "clientId": event.get("clientId"),
                                  "name": event.get("name"),
                                  "role": event.get("role")})
        else:
            msg = {"kind": ev}
            msg.update(event.get("data") or {})
            await self.send_json(msg)


class NotifyConsumer(AsyncJsonWebsocketConsumer):
    """Live notification bell. Connect to ws(s)://HOST/ws/notifs/?token=<token>."""

    async def connect(self):
        user = self.scope.get("user")
        if not user or user.is_anonymous:
            # Token login via ?token=... (browser has no session cookie).
            from urllib.parse import parse_qs

            from channels.db import database_sync_to_async
            from rest_framework.authtoken.models import Token

            query = parse_qs(self.scope.get("query_string", b"").decode())
            key = (query.get("token") or [None])[0]
            if key:
                try:
                    token = await database_sync_to_async(
                        Token.objects.select_related("user").get)(key=key)
                    user = token.user
                except Token.DoesNotExist:
                    user = None
        if not user or user.is_anonymous:
            await self.close()
            return
        self.group = "user_%d" % user.id
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    async def disconnect(self, close_code):
        if hasattr(self, "group"):
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def notify(self, event):
        await self.send_json({"kind": "notification", "id": event.get("id"),
                              "nkind": event.get("kind"), "text": event.get("text")})
