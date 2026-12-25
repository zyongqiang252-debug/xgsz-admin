#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 安全回归测试：F01(用户侧) / F02(JWT撤销与实时权限) / F03(菜单鉴权) / F04(WS/SSH) / F05(密钥校验)。"""
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

from asgiref.sync import async_to_sync
from channels.exceptions import StopConsumer
from django.conf import settings as django_settings
from django.test import TestCase, TransactionTestCase
from rest_framework.test import APIClient

from apps.account.models import User
from apps.rbac.models import Menu, Permission, Role
from consumer.ecs_webssh import EcsSSHConsumer
from consumer.webssh import SSHConsumer
from utils.jwt_token import issue_user_token, parse_payload
from utils.ws_auth import QueryAuthMiddleware


def _login_jwt(client, username, password):
    resp = client.post('/api/account/v1/user/login', {
        'username': username,
        'password': password,
    }, format='json')
    return resp.json()['data']['token']


class SecurityF01AndF02Test(TestCase):
    def setUp(self):
        self.super_role = Role.objects.create(name='超级管理员', desc='super')
        self.eng_role = Role.objects.create(name='交付工程师', desc='engineer')
        self.lead_role = Role.objects.create(name='交付主管', desc='lead')

        self.perm_profile_get = Permission.objects.create(
            name='GET /api/account/v1/user/profile',
            path=r'/api/account/v1/user/profile',
            method='GET',
        )
        self.perm_profile_post = Permission.objects.create(
            name='POST /api/account/v1/user/profile',
            path=r'/api/account/v1/user/profile',
            method='POST',
        )
        self.perm_users_get = Permission.objects.create(
            name='GET /api/account/v1/users',
            path=r'/api/account/v1/users',
            method='GET',
        )
        self.perm_change_pwd = Permission.objects.create(
            name='POST /api/account/v1/user/password/change',
            path=r'/api/account/v1/user/password/change',
            method='POST',
        )
        self.eng_role.permissions.add(
            self.perm_profile_get,
            self.perm_profile_post,
            self.perm_users_get,
            self.perm_change_pwd,
        )

        self.admin = User.objects.create_superuser(
            username='sec_admin',
            password='admin-pass-123',
            name='安全超管',
            mobile='13800001001',
            email='sec_admin@example.com',
            department='平台运维部',
            role='superadmin',
        )
        self.admin.roles.add(self.super_role)

        self.eng = User.objects.create_user(
            username='sec_eng',
            password='eng-pass-123',
            name='同名工程师',
            mobile='13800001002',
            email='sec_eng@example.com',
            department='研发一组',
            role='engineer',
        )
        self.eng.roles.add(self.eng_role)

        self.other_same_name = User.objects.create_user(
            username='sec_other',
            password='other-pass-123',
            name='同名工程师',
            mobile='13800001003',
            email='sec_other@example.com',
            department='财务部',
            role='engineer',
        )
        self.other_same_name.roles.add(self.eng_role)

        self.client = APIClient()

    def _auth_client(self, token):
        c = APIClient()
        c.credentials(HTTP_AUTHORIZATION='JWT ' + token)
        return c

    def test_jwt_payload_is_slim_and_validates_claims(self):
        token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        parsed = parse_payload(token)
        self.assertTrue(parsed['status'])
        data = parsed['data']
        self.assertEqual(data['uid'], self.eng.id)
        self.assertEqual(data['username'], 'sec_eng')
        self.assertEqual(data['tv'], 1)
        self.assertNotIn('permissions', data)

        # 缺少 exp 的 token 必须被拒绝
        import jwt as pyjwt
        raw_no_exp = pyjwt.encode(
            {'uid': self.eng.id, 'username': 'sec_eng', 'tv': 1},
            django_settings.SECRET_KEY,
            algorithm='HS256',
        )
        if isinstance(raw_no_exp, bytes):
            raw_no_exp = raw_no_exp.decode('utf-8')
        self.assertFalse(parse_payload(raw_no_exp)['status'])

    def test_disable_user_revokes_old_jwt_and_protects_last_superadmin(self):
        eng_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        admin_token = _login_jwt(self.client, 'sec_admin', 'admin-pass-123')

        eng_client = self._auth_client(eng_token)
        self.assertEqual(eng_client.get('/api/account/v1/user/profile').status_code, 200)

        admin_client = self._auth_client(admin_token)
        # 禁止禁用最后一个启用的超级管理员
        resp = admin_client.put('/api/account/v1/users', {
            'id': self.admin.id,
            'is_active': False,
        }, format='json').json()
        self.assertEqual(resp['errcode'], 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)

        # 禁用普通用户 -> 旧 JWT 立即失效
        resp = admin_client.put('/api/account/v1/users', {
            'id': self.eng.id,
            'is_active': False,
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.eng.refresh_from_db()
        self.assertFalse(self.eng.is_active)
        self.assertEqual(self.eng.token_version, 2)
        self.assertEqual(eng_client.get('/api/account/v1/user/profile').status_code, 401)

    def test_admin_reset_password_revokes_old_jwt(self):
        old_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        admin_token = _login_jwt(self.client, 'sec_admin', 'admin-pass-123')

        admin_client = self._auth_client(admin_token)
        resp = admin_client.post('/api/account/v1/user/reset_password', {
            'id': self.eng.id,
            'password': 'new-eng-pass-123',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)

        self.assertEqual(self._auth_client(old_token).get('/api/account/v1/user/profile').status_code, 401)
        new_token = _login_jwt(self.client, 'sec_eng', 'new-eng-pass-123')
        self.assertEqual(self._auth_client(new_token).get('/api/account/v1/user/profile').status_code, 200)

    def test_profile_change_password_revokes_old_jwt(self):
        old_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        resp = self._auth_client(old_token).post('/api/account/v1/user/profile', {
            'old_password': 'eng-pass-123',
            'new_password': 'self-new-pass-123',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)

        self.assertEqual(self._auth_client(old_token).get('/api/account/v1/user/profile').status_code, 401)
        new_token = _login_jwt(self.client, 'sec_eng', 'self-new-pass-123')
        self.assertEqual(self._auth_client(new_token).get('/api/account/v1/user/profile').status_code, 200)

    def test_change_pwd_view_revokes_old_jwt(self):
        old_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        resp = self._auth_client(old_token).post('/api/account/v1/user/password/change', {
            'email': 'sec_eng@example.com',
            'password': 'changed-pass-123',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.assertEqual(self._auth_client(old_token).get('/api/account/v1/user/profile').status_code, 401)

    @patch('apps.account.views.user.get_redis_connection')
    def test_reset_pwd_view_revokes_old_jwt_and_consumes_code_once(self, mock_redis_conn):
        old_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        fake_redis = MagicMock()
        fake_redis.get.return_value = b'654321'
        fake_redis.delete.side_effect = [1, 0]
        mock_redis_conn.return_value = fake_redis

        first = self.client.post('/api/account/v1/user/password/reset_pwd', {
            'username': 'sec_eng@example.com',
            'code': '654321',
            'password': 'reset-new-pass-123',
        }, format='json').json()
        self.assertEqual(first['errcode'], 0)
        self.assertEqual(self._auth_client(old_token).get('/api/account/v1/user/profile').status_code, 401)

        # 第二次复用同一验证码应被拒绝
        second = self.client.post('/api/account/v1/user/password/reset_pwd', {
            'username': 'sec_eng@example.com',
            'code': '654321',
            'password': 'another-pass-123',
        }, format='json').json()
        self.assertEqual(second['errcode'], 1011)

    def test_role_change_revokes_old_jwt_and_realtime_permissions(self):
        eng_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        admin_token = _login_jwt(self.client, 'sec_admin', 'admin-pass-123')
        admin_client = self._auth_client(admin_token)

        # 实时权限校验：收回角色权限后，无需改 token，立即返回 403
        self.eng_role.permissions.remove(self.perm_profile_get)
        self.assertEqual(self._auth_client(eng_token).get('/api/account/v1/user/profile').status_code, 403)
        self.eng_role.permissions.add(self.perm_profile_get)
        self.assertEqual(self._auth_client(eng_token).get('/api/account/v1/user/profile').status_code, 200)

        # 变更角色（新 role 方式）-> 旧 JWT 立即失效
        resp = admin_client.put('/api/account/v1/user/role', {
            'id': self.eng.id,
            'role': 'lead',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.assertEqual(self._auth_client(eng_token).get('/api/account/v1/user/profile').status_code, 401)

        # 新登录后有效，但 lead_role 未授予 profile GET 权限 -> 403
        new_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        self.assertEqual(self._auth_client(new_token).get('/api/account/v1/user/profile').status_code, 403)

        # 旧 roles[] 方式变更角色同样撤销旧 JWT 并保护最后超管
        resp = admin_client.put('/api/account/v1/user/role', {
            'id': self.eng.id,
            'roles': [self.eng_role.id],
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.assertEqual(self._auth_client(new_token).get('/api/account/v1/user/profile').status_code, 401)

        # 降级最后一个启用超管被拒绝
        demote = admin_client.put('/api/account/v1/user/role', {
            'id': self.admin.id,
            'role': 'engineer',
        }, format='json').json()
        self.assertEqual(demote['errcode'], 400)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_superuser)

    def test_f01_engineer_cannot_modify_department_and_only_sees_self_in_users(self):
        eng_token = _login_jwt(self.client, 'sec_eng', 'eng-pass-123')
        eng_client = self._auth_client(eng_token)

        resp = eng_client.post('/api/account/v1/user/profile', {
            'name': '同名工程师',
            'department': '高危特权部门',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        self.eng.refresh_from_db()
        self.assertEqual(self.eng.department, '研发一组')

        # 即使存在同名用户，非超管 GET /users 只返回本人
        users_resp = eng_client.get('/api/account/v1/users').json()
        results = users_resp['data']['results']
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['id'], self.eng.id)
        self.assertEqual(results[0]['username'], 'sec_eng')

    def test_account_post_superadmin_sets_is_superuser_true(self):
        User.objects.filter(id=self.admin.id).update(role='admin')
        admin_token = _login_jwt(self.client, 'sec_admin', 'admin-pass-123')
        resp = self._auth_client(admin_token).post('/api/account/v1/users', {
            'username': 'new_super',
            'name': '新超管',
            'password': 'super-pass-123',
            'role': 'superadmin',
        }, format='json').json()
        self.assertEqual(resp['errcode'], 0)
        created = User.objects.get(username='new_super')
        self.assertTrue(created.is_superuser)

    def test_qr_login_issues_token_with_tv_and_revokes_on_disable(self):
        create_resp = self.client.post('/api/account/v1/user/qr/create', {}, format='json').json()
        ticket = create_resp['data']['ticket']
        approve = self.client.post('/api/account/v1/user/qr/approve', {
            'ticket': ticket,
            'username': 'sec_eng',
            'password': 'eng-pass-123',
        }, format='json').json()
        self.assertEqual(approve['errcode'], 0)
        status_resp = self.client.get('/api/account/v1/user/qr/status?ticket=%s' % ticket).json()
        qr_token = status_resp['data']['payload']['token']

        self.assertEqual(self._auth_client(qr_token).get('/api/account/v1/user/profile').status_code, 200)
        admin_token = _login_jwt(self.client, 'sec_admin', 'admin-pass-123')
        self._auth_client(admin_token).put('/api/account/v1/users', {
            'id': self.eng.id,
            'is_active': False,
        }, format='json')
        self.assertEqual(self._auth_client(qr_token).get('/api/account/v1/user/profile').status_code, 401)

    @patch('apps.account.views.dingtalk.RequestResult.post')
    @patch('apps.account.views.dingtalk.RequestResult.get')
    @patch('apps.account.views.dingtalk.config')
    def test_dingtalk_disabled_user_returns_403_without_recreating(self, mock_cfg, mock_get, mock_post):
        cfg_map = {
            'DING_QR_CODE_APP_ID': 'app_id',
            'DING_QR_CODE_APP_SECRET': 'app_secret',
            'DING_REQUEST_URL': 'https://oapi.dingtalk.com',
            'DING_LOGIN_EMAIL_SUFFIX': 'example.com',
            'DING_APP_KEY': 'app_key',
            'DING_APP_SECRET': 'app_sec',
        }
        mock_cfg.side_effect = lambda k: cfg_map[k]
        mock_post.return_value = {'errcode': 0, 'user_info': {'unionid': 'u1'}}
        mock_get.side_effect = [
            {'errcode': 0, 'access_token': 'acc'},
            {'errcode': 0, 'userid': 'ding_u1'},
            {'errcode': 0, 'userid': 'ding_u1', 'email': 'sec_eng@example.com', 'name': '同名工程师', 'mobile': '13800001002'},
        ]
        self.eng.is_active = False
        self.eng.save(update_fields=['is_active'])

        resp = self.client.post('/api/account/v1/user/dingding/callback', {'code': 'tmp'}, format='json').json()
        self.assertEqual(resp['errcode'], 403)
        self.assertEqual(User.objects.filter(email='sec_eng@example.com').count(), 1)


class SecurityF03MenuPermissionTest(TestCase):
    def setUp(self):
        self.eng_role = Role.objects.create(name='交付工程师', desc='engineer')
        self.admin = User.objects.create_superuser(
            username='menu_admin', password='admin-pass-123', name='菜单超管',
            mobile='13800002001', role='superadmin',
        )
        self.eng = User.objects.create_user(
            username='menu_eng', password='eng-pass-123', name='菜单工程师',
            mobile='13800002002', role='engineer',
        )
        self.eng.roles.add(self.eng_role)
        self.menu = Menu.objects.create(name='测试菜单', path='/test', sort=1)
        self.client = APIClient()

    def test_menu_crud_forbidden_for_engineer_and_allowed_for_superadmin(self):
        # 未认证被拒
        self.assertEqual(self.client.get('/api/rbac/menu/').status_code, 401)

        eng_token = _login_jwt(self.client, 'menu_eng', 'eng-pass-123')
        eng_client = APIClient()
        eng_client.credentials(HTTP_AUTHORIZATION='JWT ' + eng_token)
        self.assertEqual(eng_client.get('/api/rbac/menu/').status_code, 403)
        self.assertEqual(eng_client.post('/api/rbac/menu/', {'name': '非法菜单', 'sort': 2}, format='json').status_code, 403)
        self.assertEqual(eng_client.put(f'/api/rbac/menu/{self.menu.id}/', {'name': '改名', 'sort': 1}, format='json').status_code, 403)
        self.assertEqual(eng_client.delete(f'/api/rbac/menu/{self.menu.id}/').status_code, 403)

        admin_token = _login_jwt(self.client, 'menu_admin', 'admin-pass-123')
        admin_client = APIClient()
        admin_client.credentials(HTTP_AUTHORIZATION='JWT ' + admin_token)
        self.assertEqual(admin_client.get('/api/rbac/menu/').status_code, 200)
        created = admin_client.post('/api/rbac/menu/', {'name': '合法菜单', 'sort': 3}, format='json')
        self.assertEqual(created.status_code, 201)
        new_id = created.json()['id']
        self.assertEqual(admin_client.put(f'/api/rbac/menu/{new_id}/', {'name': '合法菜单2', 'sort': 4}, format='json').status_code, 200)
        self.assertEqual(admin_client.delete(f'/api/rbac/menu/{new_id}/').status_code, 204)


class SecurityF04WebSocketAndSSHTest(TransactionTestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='ws_admin', password='admin-pass-123', name='WS超管',
            mobile='13800003001', role='superadmin',
        )
        self.eng = User.objects.create_user(
            username='ws_eng', password='eng-pass-123', name='WS工程师',
            mobile='13800003002', role='engineer',
        )

    def _run_ws_middleware(self, query_string):
        called = []

        async def inner_app(scope, receive, send):
            called.append(scope)

        sent = []

        async def receive():
            return {'type': 'websocket.connect'}

        async def send(msg):
            sent.append(msg)

        middleware = QueryAuthMiddleware(inner_app)
        scope = {'type': 'websocket', 'query_string': query_string}
        async_to_sync(middleware)(scope, receive, send)
        return sent, called

    def test_query_auth_middleware_rejects_invalid_and_revoked_tokens(self):
        # 缺少 token
        sent, called = self._run_ws_middleware(b'')
        self.assertEqual(sent, [{'type': 'websocket.close', 'code': 4401}])
        self.assertEqual(called, [])

        # 非法 token
        sent, called = self._run_ws_middleware(b'token=bad.jwt.token')
        self.assertEqual(sent, [{'type': 'websocket.close', 'code': 4401}])
        self.assertEqual(called, [])

        # 有效 token 放行
        token = issue_user_token(self.admin, 60)
        sent, called = self._run_ws_middleware(('token=' + token).encode('utf-8'))
        self.assertEqual(sent, [])
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]['user'].id, self.admin.id)

        # token_version 变更后旧 token 被拒
        User.objects.filter(id=self.admin.id).update(token_version=2)
        sent, called = self._run_ws_middleware(('token=' + token).encode('utf-8'))
        self.assertEqual(sent, [{'type': 'websocket.close', 'code': 4401}])
        self.assertEqual(called, [])

        # 禁用用户被拒
        eng_token = issue_user_token(self.eng, 60)
        User.objects.filter(id=self.eng.id).update(is_active=False)
        sent, called = self._run_ws_middleware(('token=' + eng_token).encode('utf-8'))
        self.assertEqual(sent, [{'type': 'websocket.close', 'code': 4401}])
        self.assertEqual(called, [])

    def test_ecs_ssh_consumer_rejects_non_superuser_before_accept(self):
        for user in (None, self.eng):
            consumer = EcsSSHConsumer()
            consumer.scope = {
                'user': user,
                'url_route': {'kwargs': {'ecs_id': 'i-1', 'cols': '80', 'rows': '24'}},
            }
            consumer.accept = MagicMock()
            consumer._init = MagicMock()
            consumer.close = MagicMock()

            consumer.connect()

            consumer.close.assert_called_once_with(code=4403)
            consumer.accept.assert_not_called()
            consumer._init.assert_not_called()
            # 未初始化 ssh/chan 时 disconnect 不抛异常
            consumer.disconnect(4403)

    @patch('consumer.webssh.KubeApi')
    def test_k8s_ssh_consumer_rejects_non_superuser_before_pod_exec_and_accept(self, mock_kube):
        for user in (None, self.eng):
            consumer = SSHConsumer()
            consumer.scope = {
                'user': user,
                'url_route': {'kwargs': {'ns': 'default', 'pod_name': 'demo', 'cols': '80', 'rows': '24'}},
            }
            consumer.accept = MagicMock()
            consumer.close = MagicMock()

            consumer.connect()

            consumer.close.assert_called_once_with(code=4403)
            consumer.accept.assert_not_called()
            mock_kube.assert_not_called()
            with self.assertRaises(StopConsumer):
                consumer.disconnect(4403)
            with self.assertRaises(StopConsumer):
                consumer.websocket_disconnect({'type': 'websocket.disconnect', 'code': 4403})


class SecurityF05SecretKeyConfigTest(TestCase):
    def _import_settings_subprocess(self, debug_val, secret_key_val):
        env = os.environ.copy()
        env['DEBUG'] = debug_val
        env['SECRET_KEY'] = secret_key_val
        for k, v in {
            'DB_TABLE': 'test_db',
            'DB_USER': 'root',
            'DB_PASS': 'test_pass',
            'DB_HOST': '127.0.0.1',
            'DB_PORT': '3306',
            'CACHES_REDIS_HOST': '127.0.0.1',
            'CACHES_REDIS_PORT': '6379',
            'CACHES_REDIS_DB': '8',
            'CACHES_REDIS_PASS': '',
            'EMAIL_USE_SSL': 'False',
            'EMAIL_HOST': 'localhost',
            'EMAIL_PORT': '25',
            'EMAIL_HOST_USER': 'u',
            'EMAIL_HOST_PASSWORD': 'p',
            'EMAIL_FROM': 'a@example.com',
        }.items():
            env.setdefault(k, v)
        return subprocess.run(
            [sys.executable, '-c', 'import xgsz_admin.settings'],
            cwd=str(django_settings.BASE_DIR),
            env=env,
            capture_output=True,
            text=True,
        )

    def test_settings_rejects_missing_or_weak_secret_in_production(self):
        for bad_secret in ('', 'dev-only-insecure-secret-key-change-in-production', 'short-key-123'):
            proc = self._import_settings_subprocess('False', bad_secret)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn('ImproperlyConfigured', proc.stderr)

        ok_proc = self._import_settings_subprocess('False', 'prod-strong-random-secret-key-1234567890')
        self.assertEqual(ok_proc.returncode, 0, ok_proc.stderr)

    def test_docker_compose_prod_requires_secret_key(self):
        compose_path = Path(django_settings.BASE_DIR).parent / 'docker-compose.prod.yml'
        content = compose_path.read_text(encoding='utf-8')
        self.assertIn('SECRET_KEY: ${SECRET_KEY:?', content)
        self.assertIn('DEBUG: "False"', content)
        self.assertIn('DB_PASS: ${DB_PASS:?', content)
