from django.urls import path
from . import views

urlpatterns = [
    path('register/', views.register, name='register'),
    path('profile/', views.profile, name='profile'),
    path('profile/delete/', views.delete_account, name='delete_account'),

    path('2fa/setup/', views.two_factor_setup, name='two_factor_setup'),
    path('2fa/verify/', views.two_factor_verify, name='two_factor_verify'),
    path('2fa/reauth/', views.two_factor_reauth, name='two_factor_reauth'),
    path('2fa/disable/', views.two_factor_disable, name='two_factor_disable'),
    path(
        '2fa/recovery-codes/regenerate/',
        views.two_factor_regenerate_codes,
        name='two_factor_regenerate_codes',
    ),
    path('2fa/replace/', views.two_factor_replace, name='two_factor_replace'),
    path('2fa/enroll/confirm/', views.two_factor_enroll_confirm, name='two_factor_enroll_confirm'),
    path('2fa/enroll/<str:token>/', views.two_factor_enroll_link, name='two_factor_enroll_link'),

    path('recovery-address/', views.recovery_address_change, name='recovery_address_change'),
    path('recovery-address/confirm/', views.recovery_address_confirm, name='recovery_address_confirm'),
    path('recovery-address/verify/<str:token>/', views.recovery_address_verify, name='recovery_address_verify'),
    path('recovery-address/approve/', views.recovery_address_approve, name='recovery_address_approve'),
    path('recovery-address/approve/<str:token>/', views.recovery_address_approve_link,
         name='recovery_address_approve_link'),
]
