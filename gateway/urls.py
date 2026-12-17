from django.urls import path

from . import ops_views, views

urlpatterns = [
    path('intents/', views.IntentListCreateView.as_view()),
    path('intents/<uuid:pk>/', views.IntentDetailView.as_view()),
    path('charges/', views.ChargeCreateView.as_view()),
    path('events/', views.EventListView.as_view()),
    path('events/<uuid:pk>/', views.EventDetailView.as_view()),
    path('events/<uuid:pk>/refunds/', views.RefundCreateView.as_view()),
    path('customers/<str:customer_ref>/cards/', views.CustomerCardsView.as_view()),
    path('cards/<uuid:pk>/', views.CardDetailView.as_view()),
    path('webhooks/paystack/', views.paystack_webhook),
    path('aims/schema/', ops_views.OpsSchemaView.as_view()),
    path('aims/changes/', ops_views.OpsChangesView.as_view()),
    path('aims/applications/', ops_views.OpsApplicationsView.as_view()),
    path('aims/applications/<uuid:pk>/', ops_views.OpsApplicationView.as_view()),
    path('aims/events/<uuid:pk>/<str:action>/', ops_views.OpsEventActionView.as_view()),
    path('aims/cards/', ops_views.OpsCardsView.as_view()),
    path('aims/cards/<uuid:pk>/deactivate/', ops_views.OpsCardDeactivateView.as_view()),
]
