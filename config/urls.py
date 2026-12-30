"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/6.0/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.contrib.auth import views as auth_views
from django.contrib.sitemaps.views import index as sitemap_index, sitemap

from users import password_reset, views as user_views
from users.headers import recovery_page
from config.views import csp_report_view, favicon, not_found, robots_txt
from blog.sitemaps import PostSitemap, CategorySitemap, StaticViewSitemap
from blog.views.media import media_file

sitemaps = {
    "posts": PostSitemap,
    "categories": CategorySitemap,
    "static": StaticViewSitemap,
}

urlpatterns = [
    # The admin's shortcut from a number to an object's page on the site: it
    # checks no right on the object (blog.admin.PostAdmin.view_on_site).
    path('admin/r/<path:rest>', not_found),
    path('admin/', admin.site.urls),

    path('csp-report/', csp_report_view, name='csp_report'),

    path(
        'sitemap.xml',
        sitemap_index,
        {'sitemaps': sitemaps, 'sitemap_url_name': 'sitemap_section'},
        name='sitemap',
    ),
    path('sitemap-<slug:section>.xml', sitemap, {'sitemaps': sitemaps}, name='sitemap_section'),
    path('robots.txt', robots_txt, name='robots_txt'),
    path('favicon.ico', favicon, name='favicon'),

    # MEDIA_URL. Images every visitor may see never get here: see the module.
    path('media/<path:name>', media_file, name='media'),

    path('', include('blog.urls')),
    path('users/', include('users.urls')),
    path('chat/', include('chat.urls')),
    # AI assistant API. Every endpoint 404s while ASSISTANT_ENABLED is off.
    path('assistant/', include('assistant.urls')),
    path('captcha/', include('captcha.urls')),
    path('', include('pages.urls')),

    path('login/', user_views.login_view, name='login'),
    path('logout/', user_views.logout_view, name='logout'),

    # W1-B (TM-23): rate-limited, uniform, trusted-origin reset requests and
    # a confirm step that re-checks the token under a row lock. See
    # users.password_reset.
    path('password-reset/', password_reset.password_reset_request, name='password_reset'),
    path(
        'password-reset/done/',
        recovery_page(auth_views.PasswordResetDoneView.as_view(
            template_name='users/password_reset_done.html',
        )),
        name='password_reset_done',
    ),
    path(
        'password-reset/confirm/<uidb64>/<token>/',
        password_reset.PasswordResetConfirm.as_view(),
        name='password_reset_confirm',
    ),
    path(
        'password-reset/complete/',
        recovery_page(auth_views.PasswordResetCompleteView.as_view(
            template_name='users/password_reset_complete.html',
        )),
        name='password_reset_complete',
    ),
]
