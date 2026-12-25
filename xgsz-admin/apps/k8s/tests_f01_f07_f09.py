#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""F01 + F07 + F09 回归测试：推理任务归属隔离、下发失败语义与集群/命名空间授权。"""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from rest_framework.test import APIClient

from apps.account.models import User
from apps.k8s.models import InferenceTask, UserClusterScope


class InferenceSecurityAndSubmitTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='k8s_admin', password='test-pass-123', name='平台超管', mobile='13800002001'
        )
        self.eng_a = User.objects.create_user(
            username='eng_a', password='test-pass-123', name='张伟', role='engineer', mobile='13800002002'
        )
        self.eng_b = User.objects.create_user(
            username='eng_b', password='test-pass-123', name='李敏', role='engineer', mobile='13800002003'
        )

    def _client_for(self, user):
        c = APIClient()
        c.force_authenticate(user=user)
        return c

    # ---------- F01: 归属隔离（不依赖可变姓名） ----------
    def test_f01_engineer_isolation_survives_name_change(self):
        t_a = InferenceTask.objects.create(
            name='task-a', cluster='kind', namespace='ns-a', image='nginx:alpine',
            owner='张伟', owner_user=self.eng_a,
        )
        t_b = InferenceTask.objects.create(
            name='task-b', cluster='kind', namespace='ns-b', image='nginx:alpine',
            owner='李敏', owner_user=self.eng_b,
        )
        t_legacy = InferenceTask.objects.create(
            name='task-legacy', cluster='kind', namespace='default', image='nginx:alpine',
            owner='李敏', owner_user=None,
        )
        # 工程师 A 把姓名改得和 B 一样，仍绝不可看到 B 或历史无 owner_user 任务
        self.eng_a.name = '李敏'
        self.eng_a.save()

        c_a = self._client_for(self.eng_a)
        with patch('utils.permissions.MyPermission.has_permission', return_value=True):
            res = c_a.get('/api/k8s/v1/inference/task').json()['data']['results']
            self.assertEqual([r['id'] for r in res], [t_a.id])
            detail_b = c_a.get('/api/k8s/v1/inference/task/%s' % t_b.id).json()
            self.assertEqual(detail_b['errcode'], 404)
            detail_legacy = c_a.get('/api/k8s/v1/inference/task/%s' % t_legacy.id).json()
            self.assertEqual(detail_legacy['errcode'], 404)

        # 超管可见全部（含历史记录）
        c_admin = self._client_for(self.admin)
        admin_res = c_admin.get('/api/k8s/v1/inference/task').json()['data']['results']
        self.assertEqual({r['id'] for r in admin_res}, {t_a.id, t_b.id, t_legacy.id})

    # ---------- F07: 推理下发失败返回 4091 ----------
    @patch('apps.k8s.views.inference.core_v1')
    @patch('apps.k8s.views.inference._check_capacity', return_value=(False, '集群资源不足：GPU 剩余 0 卡，需要 2 卡'))
    def test_f07_create_and_rerun_capacity_shortage_returns_4091(self, _cap, core_f):
        core_f.return_value = SimpleNamespace(list_namespace=lambda limit=1: SimpleNamespace(items=[]))
        c_admin = self._client_for(self.admin)
        resp = c_admin.post('/api/k8s/v1/inference/task', {
            'name': 'gpu-infer', 'cluster': 'kind', 'namespace': 'default',
            'image': 'vllm:latest', 'gpu': 2,
        }, format='json').json()
        self.assertEqual(resp['errcode'], 4091)
        self.assertEqual(resp['data']['status'], 'SUBMIT_ERROR')
        self.assertFalse(resp['data']['submitted'])
        self.assertIn('GPU 剩余 0 卡', resp['errmsg'])

        # 重跑同样返回 4091
        rerun = c_admin.post('/api/k8s/v1/inference/task/%s/rerun' % resp['data']['id'], {}, format='json').json()
        self.assertEqual(rerun['errcode'], 4091)
        self.assertEqual(rerun['data']['status'], 'SUBMIT_ERROR')
        self.assertFalse(rerun['data']['submitted'])

    @patch('apps.k8s.views.inference.core_v1')
    @patch('apps.k8s.views.inference._check_capacity', return_value=(True, '资源充足'))
    @patch('apps.k8s.views.inference.services.ensure_quota')
    @patch('apps.k8s.views.inference.services.create_resources', side_effect=RuntimeError('K8s API timeout'))
    def test_f07_create_resources_exception_returns_4091(self, _create, _quota, _cap, core_f):
        core_f.return_value = SimpleNamespace(list_namespace=lambda limit=1: SimpleNamespace(items=[]))
        c_admin = self._client_for(self.admin)
        resp = c_admin.post('/api/k8s/v1/inference/task', {
            'name': 'fail-infer', 'cluster': 'kind', 'namespace': 'default', 'image': 'nginx:alpine',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 4091)
        self.assertEqual(resp['data']['status'], 'SUBMIT_ERROR')
        self.assertFalse(resp['data']['submitted'])
        self.assertIn('K8s API timeout', resp['errmsg'])

    @patch('apps.k8s.views.inference.core_v1')
    @patch('apps.k8s.views.inference._check_capacity', return_value=(True, '资源充足'))
    @patch('apps.k8s.views.inference.services.ensure_quota')
    @patch('apps.k8s.views.inference.services.create_resources')
    def test_f07_success_returns_submitted_true(self, _create, _quota, _cap, core_f):
        core_f.return_value = SimpleNamespace(list_namespace=lambda limit=1: SimpleNamespace(items=[]))
        c_admin = self._client_for(self.admin)
        resp = c_admin.post('/api/k8s/v1/inference/task', {
            'name': 'ok-infer', 'cluster': 'kind', 'namespace': 'default', 'image': 'nginx:alpine',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.assertTrue(resp['data']['submitted'])
        self.assertEqual(resp['data']['status'], 'SUBMITTED')

    # ---------- F09: 集群/命名空间授权 ----------
    @patch('apps.k8s.views.inference.core_v1')
    @patch('apps.k8s.views.inference._check_capacity', return_value=(True, '资源充足'))
    @patch('apps.k8s.views.inference.services.ensure_quota')
    @patch('apps.k8s.views.inference.services.create_resources')
    def test_f09_namespace_scope_enforcement_and_meta_filtering(self, _create, _quota, _cap, core_f):
        core_f.return_value = SimpleNamespace(
            list_namespace=lambda limit=100: SimpleNamespace(items=[
                SimpleNamespace(metadata=SimpleNamespace(name='default')),
                SimpleNamespace(metadata=SimpleNamespace(name='prod-ai')),
                SimpleNamespace(metadata=SimpleNamespace(name='kube-system')),
            ]),
            list_pod_for_all_namespaces=lambda: SimpleNamespace(items=[]),
        )
        c_eng = self._client_for(self.eng_a)
        with patch('utils.permissions.MyPermission.has_permission', return_value=True):
            # 1. 未授权前：default / prod-ai / kube-system 全部被拒（403）
            for ns in ('default', 'prod-ai', 'kube-system'):
                r = c_eng.post('/api/k8s/v1/inference/task', {
                    'name': 't-' + ns, 'cluster': 'kind', 'namespace': ns, 'image': 'nginx:alpine',
                }, format='json').json()
                self.assertEqual(r['errcode'], 403, msg='ns=%s should be 403' % ns)

            # Meta 返回空集群/命名空间，且不泄露他人任务名
            InferenceTask.objects.create(
                name='secret-other-task', cluster='kind', namespace='prod-ai',
                image='secret-img:v1', owner='李敏', owner_user=self.eng_b,
            )
            meta_empty = c_eng.get('/api/k8s/v1/inference/meta').json()['data']
            self.assertEqual(meta_empty['namespaces'], [])
            self.assertEqual(meta_empty['clusters'], [])
            self.assertEqual(meta_empty['task_names'], [])

            # 2. 授权 prod-ai 后：prod-ai 放行，kube-system 和 default 仍拒
            UserClusterScope.objects.create(
                user=self.eng_a, cluster='kind', namespace='prod-ai', allow_inference=True
            )
            r_ok = c_eng.post('/api/k8s/v1/inference/task', {
                'name': 't-prod-ai', 'cluster': 'kind', 'namespace': 'prod-ai', 'image': 'nginx:alpine',
            }, format='json').json()
            self.assertEqual(r_ok['errcode'], 0)

            r_sys = c_eng.post('/api/k8s/v1/inference/task', {
                'name': 't-sys', 'cluster': 'kind', 'namespace': 'kube-system', 'image': 'nginx:alpine',
            }, format='json').json()
            self.assertEqual(r_sys['errcode'], 403)

            r_def = c_eng.post('/api/k8s/v1/inference/task', {
                'name': 't-def', 'cluster': 'kind', 'namespace': 'default', 'image': 'nginx:alpine',
            }, format='json').json()
            self.assertEqual(r_def['errcode'], 403)

            meta_auth = c_eng.get('/api/k8s/v1/inference/meta').json()['data']
            self.assertEqual(meta_auth['namespaces'], ['prod-ai'])
            self.assertNotIn('secret-other-task', meta_auth['task_names'])

            # 3. 非超管操作 /scopes 返回 403
            self.assertEqual(c_eng.get('/api/k8s/v1/scopes').json()['errcode'], 403)

        # 4. 超管可通过 /scopes 授权并拒绝系统命名空间
        c_admin = self._client_for(self.admin)
        bad_scope = c_admin.post('/api/k8s/v1/scopes', {
            'user_id': self.eng_b.id, 'cluster': '*', 'namespace': 'kube-system',
        }, format='json').json()
        self.assertEqual(bad_scope['errcode'], 400)
        ok_scope = c_admin.post('/api/k8s/v1/scopes', {
            'user_id': self.eng_b.id, 'cluster': 'kind', 'namespace': 'team-b',
            'allow_inference': True, 'allow_release': True,
        }, format='json').json()
        self.assertEqual(ok_scope['errcode'], 0)
        list_res = c_admin.get('/api/k8s/v1/scopes?user_id=%s' % self.eng_b.id).json()['data']
        self.assertEqual(list_res['count'], 1)
