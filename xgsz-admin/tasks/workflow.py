#!/bin/env python3
# -*- coding: utf-8 -*-

import json
import logging
import subprocess
import traceback

from django.utils import timezone

from xgsz_admin.celery import app
from apps.workflow.models import TaskExecution, PipelineExecution
from apps.workflow.validators import validate_stages, validate_steps

logger = logging.getLogger('default')


def _run_command(command, timeout=60):
    """运行 shell 命令，返回 (returncode, output)"""
    try:
        proc = subprocess.run(command, shell=True, capture_output=True, text=True,
                              timeout=timeout, encoding='utf-8', errors='replace')
        return proc.returncode, (proc.stdout or '') + (proc.stderr or '')
    except subprocess.TimeoutExpired:
        return -1, '命令执行超时'
    except Exception as e:
        return -1, '命令执行异常: %s' % str(e)


@app.task
def execute_task_template(execution_id):
    """执行任务编排模板（串行步骤，支持失败重试与 K8s Job 防重）"""
    execution = TaskExecution.objects.filter(id=execution_id).first()
    if not execution:
        return 'execution not found'

    claimed = TaskExecution.objects.filter(id=execution_id, status='PENDING').update(
        status='RUNNING', started_at=timezone.now()
    )
    if claimed == 0:
        return 'already running or finished'
    execution.refresh_from_db()

    try:
        template = execution.template
        if not template:
            execution.status = 'FAILED'
            execution.log = '关联任务模板不存在'
            execution.steps_result = '[]'
            execution.finished_at = timezone.now()
            execution.save()
            return 'FAILED'

        target = (getattr(template, 'target_type', 'local') or 'local')
        cluster = (getattr(template, 'cluster', '') or 'kind')
        namespace = (getattr(template, 'namespace', '') or 'default')
        execution.target_type = target
        execution.cluster = cluster if target == 'k8s' else None
        execution.namespace = namespace if target == 'k8s' else None
        execution.save(update_fields=['target_type', 'cluster', 'namespace'])

        try:
            steps, _ = validate_steps(template.steps)
        except ValueError as ve:
            execution.status = 'FAILED'
            execution.log = '步骤配置不合法：%s' % str(ve)
            execution.steps_result = '[]'
            execution.finished_at = timezone.now()
            execution.save()
            return 'FAILED'

        results = []
        full_log = []
        failed_count = 0
        force_failed = False
        full_log.append('执行方式：%s%s' % ('K8s Job（真实调度）' if target == 'k8s' else '本机执行（演示）',
                                        ('，目标 %s/%s' % (cluster, namespace)) if target == 'k8s' else ''))

        for i, step in enumerate(steps):
            name = step.get('name', '步骤%d' % (i + 1))
            command = step.get('command', '')
            retry = int(step.get('retry', 0) or 0)
            timeout = int(step.get('timeout') or (60 if target == 'local' else 300))

            full_log.append('[步骤 %d/%d] %s: %s' % (i + 1, len(steps), name, command))

            ok, output, job_name = False, '', ''
            attempts = []
            if target == 'k8s':
                from apps.workflow.k8s_job import run_step_job, StepJobError
                image = (step.get('image') or getattr(template, 'image', '') or 'nginx:alpine').strip()
                cpu = (step.get('cpu') or getattr(template, 'cpu', '') or '500m').strip()
                mem = (step.get('memory') or getattr(template, 'memory', '') or '256Mi').strip()
                gpu = step.get('gpu', getattr(template, 'gpu', 0))
                full_log.append('  镜像 %s · CPU %s · 内存 %s · GPU %s' % (image, cpu, mem, gpu))
                for attempt in range(retry + 1):
                    cand_job = 'xgsz-wf-e%s-s%d-a%d' % (execution.id, i + 1, attempt + 1)
                    attempt_rec = {
                        'attempt': attempt + 1,
                        'job': cand_job,
                        'phase': 'Submitting',
                        'ok': False,
                        'terminated': False,
                    }
                    attempts.append(attempt_rec)
                    # 调用 K8s 创建前先持久化本次尝试与确定性 Job 名，避免崩溃失踪
                    pending_step = {
                        'name': name, 'command': command, 'status': 'RUNNING',
                        'job': cand_job, 'output': '', 'attempts': list(attempts),
                    }
                    execution.steps_result = json.dumps(results + [pending_step], ensure_ascii=False)
                    execution.save(update_fields=['steps_result'])

                    attempt_terminated = False
                    try:
                        r = run_step_job(
                            cluster=cluster, namespace=namespace, step_name=name,
                            image=image, command=command, cpu=cpu, memory=mem,
                            gpu=gpu, timeout=timeout, job_name=cand_job,
                        )
                        ok = bool(r['ok'])
                        job_name = r['job']
                        attempt_terminated = bool(r.get('terminated', ok))
                        attempt_rec.update({
                            'job': job_name,
                            'phase': r.get('phase', ''),
                            'ok': ok,
                            'terminated': attempt_terminated,
                        })
                        output = 'Job %s（%s，%ss）\n%s' % (
                            r['job'], r['phase'], r['elapsed'], r.get('output') or ''
                        )
                    except StepJobError as e:
                        ok, output, job_name = False, str(e), cand_job
                        attempt_rec.update({'phase': 'Error', 'ok': False, 'terminated': False})
                    except Exception as e:
                        logger.error('K8s 步骤执行异常: %s' % str(e))
                        ok, output, job_name = False, 'K8s 步骤执行异常：%s' % str(e)[:200], cand_job
                        attempt_rec.update({'phase': 'Exception', 'ok': False, 'terminated': False})

                    if ok:
                        break
                    if attempt < retry:
                        if not attempt_terminated:
                            full_log.append('  旧 Job %s 未确认终止，为防止重复执行已中止重试' % cand_job)
                            force_failed = True
                            break
                        full_log.append('  失败，重试 %d/%d ...' % (attempt + 1, retry))
            else:
                rc = -1
                for attempt in range(retry + 1):
                    rc, output = _run_command(command, timeout)
                    attempts.append({
                        'attempt': attempt + 1,
                        'job': '',
                        'phase': 'Succeeded' if rc == 0 else 'Failed',
                        'ok': rc == 0,
                        'terminated': True,
                    })
                    if rc == 0:
                        break
                    if attempt < retry:
                        full_log.append('  失败，重试 %d/%d ...' % (attempt + 1, retry))
                ok = (rc == 0)

            step_status = 'SUCCEEDED' if ok else 'FAILED'
            if step_status == 'FAILED':
                failed_count += 1

            results.append({
                'name': name, 'command': command, 'status': step_status,
                'job': job_name, 'output': (output or '')[:2000], 'attempts': attempts,
            })
            full_log.append('  结果: %s' % step_status)
            if output:
                full_log.append(output[:2000])
            if force_failed:
                break

        execution.steps_result = json.dumps(results, ensure_ascii=False)
        execution.log = '\n'.join(full_log)
        if force_failed or failed_count == len(steps):
            execution.status = 'FAILED'
        elif failed_count == 0:
            execution.status = 'SUCCEEDED'
        else:
            execution.status = 'PARTIAL'
        execution.finished_at = timezone.now()
        execution.save()
        if execution.status in ('FAILED', 'PARTIAL'):
            try:
                from tasks.ops import send_webhook
                send_webhook('【芯光数智】任务编排执行异常：%s（状态 %s）' % (execution.name, execution.status))
            except Exception:
                pass
        return execution.status
    except Exception as exc:
        logger.error('任务编排执行异常: %s' % traceback.format_exc())
        execution.status = 'FAILED'
        execution.log = ((execution.log + '\n') if execution.log else '') + ('执行器异常：%s' % str(exc)[:1000])
        execution.finished_at = timezone.now()
        execution.save()
        return 'FAILED'


@app.task
def execute_pipeline(pipeline_execution_id):
    """执行 CI/CD 流水线（阶段串行，失败即停）"""
    pe = PipelineExecution.objects.filter(id=pipeline_execution_id).first()
    if not pe:
        return 'execution not found'

    claimed = PipelineExecution.objects.filter(id=pipeline_execution_id, status='PENDING').update(status='BUILDING')
    if claimed == 0:
        return 'already running or finished'
    pe.refresh_from_db()

    try:
        pipeline = pe.pipeline
        try:
            stages, _ = validate_stages(pipeline.stages if pipeline else None)
        except ValueError as ve:
            pe.log = '阶段配置不合法：%s' % str(ve)
            pe.status = 'FAILED'
            pe.finished_at = timezone.now()
            pe.save()
            return 'FAILED'

        log = []
        failed = False
        for i, stage in enumerate(stages):
            name = stage.get('name', '阶段%d' % (i + 1))
            command = stage.get('command', '')
            stage_timeout = int(stage.get('timeout') or 120)
            log.append('[阶段 %d/%d] %s: %s' % (i + 1, len(stages), name, command))
            pe.status = 'BUILDING' if i == 0 else 'DEPLOYING'
            pe.save(update_fields=['status'])
            rc, output = _run_command(command, stage_timeout)
            log.append('  结果: %s' % ('成功' if rc == 0 else '失败'))
            if output:
                log.append(output[:2000])
            if rc != 0:
                failed = True
                break

        pe.log = '\n'.join(log)
        pe.status = 'FAILED' if failed else 'SUCCEEDED'
        pe.finished_at = timezone.now()
        pe.save()
        if pe.status == 'FAILED':
            try:
                from tasks.ops import send_webhook
                send_webhook('【芯光数智】流水线执行失败：%s（版本 %s）' % (pe.name, pe.version or '-'))
            except Exception:
                pass
        return pe.status
    except Exception as exc:
        logger.error('流水线执行异常: %s' % traceback.format_exc())
        pe.log = ((pe.log + '\n') if pe.log else '') + ('流水线执行异常：%s' % str(exc)[:1000])
        pe.status = 'FAILED'
        pe.finished_at = timezone.now()
        pe.save()
        return 'FAILED'
