#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""集群与命名空间授权校验工具。"""

import re

from apps.k8s.models import UserClusterScope

SYSTEM_NAMESPACES = frozenset({'kube-system', 'kube-public', 'kube-node-lease'})
NS_PATTERN = re.compile(r'^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$')

SCOPE_FIELD_MAP = {
    'inference': 'allow_inference',
    'release': 'allow_release',
    'workflow': 'allow_workflow',
}


def normalize_target(cluster, namespace):
    """规范化集群与命名空间并校验命名空间 RFC 1123 DNS 标签格式"""
    cluster_norm = (cluster or '').strip()
    ns_norm = (namespace or 'default').strip()
    if not ns_norm or not NS_PATTERN.match(ns_norm):
        raise ValueError('命名空间格式不合法（需符合 K8s RFC 1123 DNS 标签格式）：%s' % ns_norm)
    return cluster_norm, ns_norm


def is_privileged_admin(user):
    """是否为超级管理员 / 管理员"""
    return bool(getattr(user, 'is_superuser', False)) or getattr(user, 'role', '') in ('superadmin', 'admin')


def check_cluster_namespace_permission(user, cluster, namespace, scope_type='inference'):
    """校验用户是否有权在指定集群与命名空间执行操作，返回 (ok, errmsg, cluster_norm, ns_norm)"""
    try:
        cluster_norm, ns_norm = normalize_target(cluster, namespace)
    except ValueError as e:
        return False, str(e), (cluster or '').strip(), (namespace or '').strip()

    field_name = SCOPE_FIELD_MAP.get(scope_type)
    if not field_name:
        return False, '未知授权类型：%s' % scope_type, cluster_norm, ns_norm

    if is_privileged_admin(user):
        return True, '', cluster_norm, ns_norm

    if ns_norm in SYSTEM_NAMESPACES:
        return False, '禁止操作受保护的系统命名空间：%s' % ns_norm, cluster_norm, ns_norm

    user_id = getattr(user, 'id', None)
    if not user_id:
        return False, '未登录或无权操作目标命名空间：%s' % ns_norm, cluster_norm, ns_norm

    cluster_candidates = [cluster_norm, '*'] if cluster_norm else ['', '*']
    allowed = UserClusterScope.objects.filter(
        user_id=user_id,
        cluster__in=cluster_candidates,
        namespace__in=[ns_norm, '*'],
        **{field_name: True}
    ).exists()
    if not allowed:
        return (
            False,
            '未获得集群 %s / 命名空间 %s 的操作授权，请联系管理员配置' % (cluster_norm or '默认', ns_norm),
            cluster_norm,
            ns_norm,
        )
    return True, '', cluster_norm, ns_norm


def allowed_scopes_for_user(user, scope_type='inference'):
    """返回用户已授权的集群与命名空间摘要，供元信息接口过滤"""
    if is_privileged_admin(user):
        return {
            'is_admin': True,
            'all_clusters': True,
            'clusters': set(),
            'all_namespaces': True,
            'namespaces': set(),
        }
    field_name = SCOPE_FIELD_MAP.get(scope_type)
    user_id = getattr(user, 'id', None)
    if not field_name or not user_id:
        return {
            'is_admin': False,
            'all_clusters': False,
            'clusters': set(),
            'all_namespaces': False,
            'namespaces': set(),
        }

    rows = UserClusterScope.objects.filter(user_id=user_id, **{field_name: True}).values_list('cluster', 'namespace')
    all_clusters = False
    clusters = set()
    all_namespaces = False
    namespaces = set()
    for c, ns in rows:
        c_norm = (c or '').strip()
        ns_norm = (ns or '').strip()
        if c_norm == '*':
            all_clusters = True
        elif c_norm:
            clusters.add(c_norm)
        if ns_norm == '*':
            all_namespaces = True
        elif ns_norm and ns_norm not in SYSTEM_NAMESPACES:
            namespaces.add(ns_norm)
    return {
        'is_admin': False,
        'all_clusters': all_clusters,
        'clusters': clusters,
        'all_namespaces': all_namespaces,
        'namespaces': namespaces,
    }
