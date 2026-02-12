---
name: django_rest
description: "Django REST API 开发指引"
tags: [django, rest, api, backend, python]
---

# Django REST API 开发指引

## 项目结构

```
app_name/
  models.py         # 数据模型
  serializers.py    # DRF 序列化器
  views.py          # API 视图
  urls.py           # URL 路由
  permissions.py    # 自定义权限
  filters.py        # 查询过滤器
  tests.py          # 单元测试
```

## 模型定义

```python
from django.db import models
import uuid

class BaseModel(models.Model):
    """所有模型的基类，提供通用字段。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
```

## 序列化器

```python
from rest_framework import serializers

class ItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = Item
        fields = ['id', 'name', 'description', 'created_at']
        read_only_fields = ['id', 'created_at']
```

## 视图

优先使用 `ModelViewSet`，简单场景用 `APIView`：

```python
from rest_framework import viewsets, permissions

class ItemViewSet(viewsets.ModelViewSet):
    queryset = Item.objects.all()
    serializer_class = ItemSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return super().get_queryset().filter(owner=self.request.user)

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)
```

## URL 路由

```python
from rest_framework.routers import DefaultRouter

router = DefaultRouter()
router.register(r'items', ItemViewSet, basename='item')

urlpatterns = router.urls
```

## 分页

```python
# settings.py
REST_FRAMEWORK = {
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 20,
}
```

## 错误处理

- 使用 DRF 内置异常（`ValidationError`, `NotFound`, `PermissionDenied`）
- 自定义异常继承 `rest_framework.exceptions.APIException`
- 返回统一错误格式

## 查询优化

```python
# 使用 select_related 优化外键查询
queryset = Order.objects.select_related('customer', 'product').all()

# 使用 prefetch_related 优化多对多查询
queryset = Author.objects.prefetch_related('books').all()

# 避免 N+1 查询：始终在 get_queryset 中做好预加载
```

## 测试

```python
from rest_framework.test import APITestCase
from rest_framework import status

class ItemAPITest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='test', password='test')
        self.client.force_authenticate(user=self.user)

    def test_create_item(self):
        response = self.client.post('/api/items/', {'name': 'Test'})
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
```
