from django.urls import path

from . import views

app_name = "accounts"

urlpatterns = [
    path("profile/ai/", views.ai_preference, name="ai-preference"),
    path('profile/', views.profile_view, name='profile'),
    path('delete/', views.delete_account_view, name='delete-account'),
]