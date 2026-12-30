from django.urls import re_path

from . import consumers

websocket_urlpatterns = [
    re_path(r'^ws/chat/support/$', consumers.SupportInboxConsumer.as_asgi()),
    re_path(r'^ws/chat/(?P<session_id>\d{1,18})/$', consumers.ChatConsumer.as_asgi()),
    # Any other path. Without it the router raises, and every such request
    # leaves a traceback in the log.
    re_path(r'', consumers.UnknownPathConsumer.as_asgi()),
]
