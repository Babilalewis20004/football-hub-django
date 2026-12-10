from django.urls import path

from . import views

app_name = 'assistant'

urlpatterns = [
    path('conversations/', views.conversations, name='conversations'),
    path('conversations/<uuid:conversation_id>/messages/', views.conversation_messages, name='messages'),
    path('conversations/<uuid:conversation_id>/delete/', views.delete_conversation, name='delete_conversation'),
    path('messages/<int:message_id>/feedback/', views.message_feedback, name='feedback'),
]
