from django.urls import path

from . import views

app_name = 'vouchers'

urlpatterns = [
    path('', views.rule_list, name='rule_list'),
    path('new/', views.rule_create, name='rule_create'),
    path('<uuid:id>/', views.rule_detail, name='rule_detail'),
    path('<uuid:id>/edit/', views.rule_edit, name='rule_edit'),
    path('<uuid:id>/sync/', views.rule_sync, name='rule_sync'),
    path('<uuid:id>/delete/', views.rule_delete, name='rule_delete'),
]
