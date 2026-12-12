from django.contrib import admin
from django.urls import path, include
from django.views.generic import RedirectView
from django.conf import settings
from django.conf.urls.static import static
from core.urls import dashboard_urlpatterns, trader_urlpatterns, transaction_urlpatterns, transfer_urlpatterns, payment_method_urlpatterns, wallet_urlpatterns, stock_urlpatterns
from core.views import ClearSessionView, ContactMessageView, CryptoPriceListView, NewsListView, SyncTriggerView

urlpatterns = [
    path("",                          RedirectView.as_view(url="/panel/", permanent=False)),
    path("admin/",                   admin.site.urls),
    path("api/auth/",                include("core.urls")),
    path("api/clear-session/",       ClearSessionView.as_view(),        name="clear-session"),
    path("api/transactions/",        include(transaction_urlpatterns)),
    path("api/dashboard/",           include(dashboard_urlpatterns)),
    path("api/traders/",             include(trader_urlpatterns)),
    path("api/transfer/",            include(transfer_urlpatterns)),
    path("api/payment-methods/",     include(payment_method_urlpatterns)),
    path("api/wallets/",             include(wallet_urlpatterns)),
    path("api/contact/",            ContactMessageView.as_view(),       name="contact-message"),
    path("api/news/",                NewsListView.as_view(),             name="news-list"),
    path("api/stocks/",             include(stock_urlpatterns)),
    path("api/crypto-prices/",      CryptoPriceListView.as_view(),      name="crypto-prices"),
    path("api/sync/<str:sync_type>/", SyncTriggerView.as_view(),        name="sync-trigger"),
    path("panel/",                   include("dashboard.urls", namespace="panel")),
]

# Serve media files in development
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
