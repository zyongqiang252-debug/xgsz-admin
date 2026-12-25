#!/bin/env python3
# -*- coding: utf-8 -*-

# Copyright: (c) SmallFlyingPigs Organization. https://github.com/small-flying-pigs
# Copyright: (c) <pigs@dnsjia.com>
# Released under the AGPL-3.0 License.


"""
# @File  : permissions.py
# @Author: 风哥
# @Email: gujiwork@outlook.com
# @Date  : 2020/12/1
# @Desc  :
"""

import re
import logging

from rest_framework.permissions import BasePermission
from rest_framework.exceptions import PermissionDenied
from django.urls import URLPattern

from apps.rbac.models import Role

logger = logging.getLogger('default')


class MyPermission(BasePermission):
    """
    权限认证
    """

    def __init__(self):
        # 不需要权限的路径
        self.common_paths = ['/user/login/']

    def has_permission(self, request, view):
        current_url = request.path_info
        method = request.method
        p = re.compile(r'([a-zA-Z]|[0-9]|[.])|(/.*)')
        url = p.findall(current_url)[0][1]
        if url == '/':
            raise PermissionDenied('不能访问该路径')
        for i in self.common_paths:
            i = '^{}$'.format(i)
            flag = re.match(i, url)
            if flag:
                return True
        # 超级管理员拥有全部权限
        if getattr(request.user, 'is_superuser', False):
            return True
        if not request.user or not getattr(request.user, 'is_authenticated', False):
            return False

        rows = Role.objects.filter(user__id=request.user.id).values(
            'permissions__path', 'permissions__method'
        )
        permissions = {}
        for row in rows:
            perm_path = row.get('permissions__path')
            perm_method = row.get('permissions__method')
            if perm_path is None:
                continue
            permissions.setdefault(perm_path, set())
            if perm_method:
                permissions[perm_path].add(perm_method)

        for path, methods in permissions.items():
            pattern = '^{}$'.format(path)
            if re.match(pattern, url):
                if method in methods or '*' in methods:
                    return True
        logger.warning('用户无权限访问url：%s' % url)
        return False


def get_all_paths(patterns, pre_fix, result):
    """
    获取项目URL
    """
    for item in patterns:
        part = item.pattern.regex.pattern.strip("^$")
        if isinstance(item, URLPattern):
            if not pre_fix.startswith('/admin'):
                result.append(pre_fix.lstrip(r'[a-zA-Z]|v[a-zA-Z]|[0-9]|[.]|(/.*)') + part)
        else:
            get_all_paths(item.url_patterns, pre_fix + part, result=result)

    return result
