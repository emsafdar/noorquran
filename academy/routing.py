from django.urls import re_path

from . import consumers

websocket_urlpatterns = [
    re_path(r"^ws/class/(?P<room>[^/]+)/$", consumers.ClassroomConsumer.as_asgi()),
    re_path(r"^ws/notifs/$", consumers.NotifyConsumer.as_asgi()),
]
