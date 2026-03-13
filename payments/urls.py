"""
Payment URL configuration.
"""

from django.urls import path

from . import views

urlpatterns = [
    path(
        'create-order/',
        views.CreateOrderView.as_view(),
        name='payment-create-order',
    ),
    path(
        'alipay/notify/',
        views.AlipayNotifyView.as_view(),
        name='payment-alipay-notify',
    ),
    path(
        'wechat/notify/',
        views.WechatNotifyView.as_view(),
        name='payment-wechat-notify',
    ),
    path(
        'order-status/<str:order_no>/',
        views.OrderStatusView.as_view(),
        name='payment-order-status',
    ),
]
