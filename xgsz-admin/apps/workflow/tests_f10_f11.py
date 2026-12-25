#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""F10 + F11 回归测试：编排/流水线严格校验、worker 异常兜底与 K8s Job 级联终止防重。"""

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase
from kubernetes.client.rest import ApiException
from rest_framework.test import APIClient

from apps.account.models import User
from apps.k8s.models import UserClusterScope
from apps.workflow import k8s_job
from apps.workflow.models import Pipeline, PipelineExecution, TaskExecution, TaskTemplate
from tasks.workflow import execute_pipeline, execute_task_template


class WorkflowValidationAndSafetyTest(TestCase):
    def setUp(self):
        self.admin = User.objects.create_superuser(
            username='wf_super', password='test-pass-123', name='编排超管', mobile='13800004001'
        )
        self.eng = User.objects.create_user(
            username='wf_eng', password='test-pass-123', name='编排工程师', role='engineer', mobile='13800004002'
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.admin)

    # ---------- F10: 接口与 worker 严格校验 ----------
    def test_f10_invalid_steps_rejected_at_template_create(self):
        bad_payloads = [
            [],
            '{bad',
            {'command': 'echo 1'},
            [{'name': 's1', 'command': '   '}],
            [{'name': 's1', 'command': 'echo 1', 'retry': True}],
            [{'name': 's1', 'command': 'echo 1', 'retry': 11}],
            [{'name': 's1', 'command': 'echo 1', 'timeout': 0}],
            [{'name': 's1', 'command': 'echo 1', 'timeout': False}],
            [{'name': 's1', 'command': 'echo 1', 'gpu': 1.5}],
        ]
        for steps in bad_payloads:
            resp = self.client.post('/api/workflow/v1/task/template', {
                'name': 'bad-tpl', 'steps': steps, 'target_type': 'k8s',
            }, format='json').json()
            self.assertEqual(resp['errcode'], 400, msg='steps=%r should be 400' % (steps,))

    def test_f10_invalid_stages_rejected_at_pipeline_create(self):
        for stages in ([], '{bad', {'a': 1}, [{'command': ''}], [{'command': 'echo 1', 'timeout': True}]):
            resp = self.client.post('/api/workflow/v1/pipeline', {
                'name': 'bad-pipe', 'stages': stages,
            }, format='json').json()
            self.assertEqual(resp['errcode'], 400)

    def test_f10_non_admin_cannot_create_local_template_or_pipeline_or_unauth_k8s(self):
        c_eng = APIClient()
        c_eng.force_authenticate(user=self.eng)
        with patch('utils.permissions.MyPermission.has_permission', return_value=True):
            r_local = c_eng.post('/api/workflow/v1/task/template', {
                'name': 'eng-local', 'steps': [{'command': 'id'}], 'target_type': 'local',
            }, format='json').json()
            self.assertEqual(r_local['errcode'], 403)

            r_pipe = c_eng.post('/api/workflow/v1/pipeline', {
                'name': 'eng-pipe', 'stages': [{'command': 'id'}],
            }, format='json').json()
            self.assertEqual(r_pipe['errcode'], 403)

            r_k8s = c_eng.post('/api/workflow/v1/task/template', {
                'name': 'eng-k8s', 'steps': [{'command': 'echo ok'}],
                'target_type': 'k8s', 'cluster': 'kind', 'namespace': 'prod-wf',
            }, format='json').json()
            self.assertEqual(r_k8s['errcode'], 403)

            UserClusterScope.objects.create(
                user=self.eng, cluster='kind', namespace='prod-wf', allow_inference=False, allow_workflow=True
            )
            r_k8s_ok = c_eng.post('/api/workflow/v1/task/template', {
                'name': 'eng-k8s-ok', 'steps': [{'command': 'echo ok'}],
                'target_type': 'k8s', 'cluster': 'kind', 'namespace': 'prod-wf',
            }, format='json').json()
            self.assertEqual(r_k8s_ok['errcode'], 0)

    def test_f10_worker_invalid_or_crashing_execution_marks_failed_with_finished_at(self):
        # 1. 历史非法空步骤模板 -> FAILED（绝不 SUCCEEDED）
        tpl_empty = TaskTemplate.objects.create(name='legacy-empty', steps='[]', target_type='local')
        ex1 = TaskExecution.objects.create(template=tpl_empty, name='ex-empty')
        status = execute_task_template(ex1.id)
        self.assertEqual(status, 'FAILED')
        ex1.refresh_from_db()
        self.assertEqual(ex1.status, 'FAILED')
        self.assertIsNotNone(ex1.finished_at)

        # 2. 模板步骤非法 JSON
        tpl_bad = TaskTemplate.objects.create(name='legacy-bad', steps='{bad', target_type='local')
        ex2 = TaskExecution.objects.create(template=tpl_bad, name='ex-bad')
        self.assertEqual(execute_task_template(ex2.id), 'FAILED')
        ex2.refresh_from_db()
        self.assertEqual(ex2.status, 'FAILED')
        self.assertIsNotNone(ex2.finished_at)

        # 3. 执行器内部异常兜底落 FAILED + finished_at
        tpl_ok = TaskTemplate.objects.create(
            name='crash-tpl', steps=json.dumps([{'name': 's1', 'command': 'echo hi'}]), target_type='local'
        )
        ex3 = TaskExecution.objects.create(template=tpl_ok, name='ex-crash')
        with patch('tasks.workflow._run_command', side_effect=RuntimeError('boom')):
            self.assertEqual(execute_task_template(ex3.id), 'FAILED')
        ex3.refresh_from_db()
        self.assertEqual(ex3.status, 'FAILED')
        self.assertIsNotNone(ex3.finished_at)

        # 4. 流水线空阶段 -> FAILED
        pipe_bad = Pipeline.objects.create(name='bad-p', stages='[]')
        pe = PipelineExecution.objects.create(pipeline=pipe_bad, name='pe-bad')
        self.assertEqual(execute_pipeline(pe.id), 'FAILED')
        pe.refresh_from_db()
        self.assertEqual(pe.status, 'FAILED')
        self.assertIsNotNone(pe.finished_at)

    # ---------- F11: K8s Job 前台级联终止与防双跑 ----------
    @patch('apps.workflow.k8s_job.time.sleep', return_value=None)
    @patch('apps.workflow.k8s_job._pod_output', return_value='pull error log')
    @patch('apps.workflow.k8s_job._pod_problem', return_value=('ImagePullBackOff', 'manifest unknown'))
    @patch('apps.workflow.k8s_job.core_v1')
    @patch('apps.workflow.k8s_job.batch_v1')
    def test_f11_pod_problem_calls_foreground_delete_and_verifies_termination(
        self, batch_f, core_f, _prob, _out, _sleep
    ):
        calls = {'deleted_policy': None, 'read_count': 0}

        def read_job(name, namespace):
            calls['read_count'] += 1
            if calls['read_count'] == 1:
                return SimpleNamespace(status=SimpleNamespace(conditions=[]))
            raise ApiException(status=404, reason='Not Found')

        def delete_job(name, namespace, propagation_policy=None):
            calls['deleted_policy'] = propagation_policy

        batch_f.return_value = SimpleNamespace(
            create_namespaced_job=lambda namespace, body: None,
            read_namespaced_job_status=read_job,
            delete_namespaced_job=delete_job,
        )
        core_f.return_value = SimpleNamespace(
            list_namespaced_pod=lambda namespace, label_selector=None: SimpleNamespace(items=[])
        )

        res = k8s_job.run_step_job(
            cluster='kind', namespace='default', step_name='s1',
            command='echo 1', timeout=30, job_name='xgsz-wf-fixed-1',
        )
        self.assertFalse(res['ok'])
        self.assertEqual(res['phase'], 'ImagePullBackOff')
        self.assertEqual(calls['deleted_policy'], 'Foreground')
        self.assertTrue(res['terminated'])
        self.assertEqual(res['job'], 'xgsz-wf-fixed-1')

    @patch('apps.workflow.k8s_job._pod_output', return_value='')
    @patch('apps.workflow.k8s_job._terminate_job', return_value=(True, 'terminated'))
    @patch('apps.workflow.k8s_job.core_v1')
    @patch('apps.workflow.k8s_job.batch_v1')
    def test_f11_timeout_triggers_terminate_job(self, batch_f, core_f, term_mock, _out):
        batch_f.return_value = SimpleNamespace(
            create_namespaced_job=lambda namespace, body: None,
            read_namespaced_job_status=lambda name, namespace: SimpleNamespace(status=SimpleNamespace(conditions=[])),
        )
        core_f.return_value = SimpleNamespace(
            list_namespaced_pod=lambda namespace, label_selector=None: SimpleNamespace(items=[])
        )
        # 使 while time.time() < deadline 立即超时退出循环
        with patch('apps.workflow.k8s_job.time.time', side_effect=[100.0, 2000.0, 2001.0]):
            res = k8s_job.run_step_job(cluster='kind', namespace='default', step_name='t1', command='sleep 99', timeout=10)
        self.assertFalse(res['ok'])
        self.assertEqual(res['phase'], 'Timeout')
        self.assertTrue(res['terminated'])
        term_mock.assert_called_once()

    @patch('apps.workflow.k8s_job.run_step_job')
    def test_f11_unterminated_old_job_aborts_retry_and_marks_failed(self, run_mock):
        run_mock.return_value = {
            'ok': False, 'output': 'still running pod', 'job': 'xgsz-wf-e1-s1-a1',
            'phase': 'Timeout', 'elapsed': 10.0, 'message': '超时',
            'terminated': False, 'cleanup_msg': '仍有活跃 Pod',
        }
        tpl = TaskTemplate.objects.create(
            name='retry-k8s',
            steps=json.dumps([
                {'name': 'step1', 'command': 'run.sh', 'retry': 2, 'timeout': 30},
                {'name': 'step2', 'command': 'echo next'},
            ]),
            target_type='k8s', cluster='kind', namespace='default',
        )
        ex = TaskExecution.objects.create(template=tpl, name='ex-no-dup')
        status = execute_task_template(ex.id)
        self.assertEqual(status, 'FAILED')
        self.assertEqual(run_mock.call_count, 1)
        ex.refresh_from_db()
        self.assertEqual(ex.status, 'FAILED')
        self.assertIn('未确认终止', ex.log)
        steps_res = json.loads(ex.steps_result)
        self.assertEqual(len(steps_res), 1)
        self.assertEqual(steps_res[0]['attempts'][0]['job'], 'xgsz-wf-e%s-s1-a1' % ex.id)

    @patch('apps.workflow.k8s_job.run_step_job')
    def test_f11_terminated_old_job_allows_retry_and_records_attempts(self, run_mock):
        run_mock.side_effect = [
            {
                'ok': False, 'output': 'err1', 'job': 'j1', 'phase': 'Failed',
                'elapsed': 1.0, 'message': 'failed', 'terminated': True, 'cleanup_msg': 'gone',
            },
            {
                'ok': True, 'output': 'ok2', 'job': 'j2', 'phase': 'Succeeded',
                'elapsed': 1.0, 'message': 'ok', 'terminated': True, 'cleanup_msg': 'done',
            },
        ]
        tpl = TaskTemplate.objects.create(
            name='retry-k8s-ok',
            steps=json.dumps([{'name': 'step1', 'command': 'run.sh', 'retry': 1, 'timeout': 30}]),
            target_type='k8s', cluster='kind', namespace='default',
        )
        ex = TaskExecution.objects.create(template=tpl, name='ex-retry-ok')
        status = execute_task_template(ex.id)
        self.assertEqual(status, 'SUCCEEDED')
        self.assertEqual(run_mock.call_count, 2)
        ex.refresh_from_db()
        steps_res = json.loads(ex.steps_result)
        self.assertEqual(len(steps_res[0]['attempts']), 2)
        self.assertEqual(run_mock.call_args_list[0][1]['job_name'], 'xgsz-wf-e%s-s1-a1' % ex.id)
        self.assertEqual(run_mock.call_args_list[1][1]['job_name'], 'xgsz-wf-e%s-s1-a2' % ex.id)
