from django.urls import path

from . import views

urlpatterns = [
    path('<int:session_id>/messages/', views.chat_messages, name='chat_messages'),
    path('<int:session_id>/close/', views.close_chat, name='chat_close'),

    path('support/', views.support_inbox, name='support_inbox'),
    path('support/<int:session_id>/', views.support_chat_room, name='support_chat_room'),
    path('support/<int:session_id>/claim/', views.claim_chat, name='support_chat_claim'),
    path('support/<int:session_id>/read/', views.mark_read, name='support_chat_read'),
]
