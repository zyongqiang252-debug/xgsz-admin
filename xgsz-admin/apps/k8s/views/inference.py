#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import json
import logging

from kubernetes import client
from kubernetes.client.rest import ApiException
from rest_framework.views import APIView

from apps.k8s.models import InferenceTask, UserClusterScope
from apps.k8s.scope import (
    SYSTEM_NAMESPACES,
    allowed_scopes_for_user,
    check_cluster_namespace_permission,
    is_privileged_admin,
    normalize_target,
)
from apps.k8s.serializers.inference import InferenceTaskSerializer
from apps.k8s import services
from utils.authorization import MyAuthentication
from utils.http_response import APIResponse
from utils.permissions import MyPermission
from utils.pagination import MyPageNumberPagination
from utils.k8s_client import core_v1

logger = logging.getLogger('default')


def _audit(action, resource, detail, operator, result='成功'):
    try:
        from apps.ops.views import record_audit
        record_audit(operator, action, resource=resource, detail=detail, result=result)
    except Exception:
        pass


def _ops_log(level, source, message, detail=None, operator=None):
    try:
        from apps.ops.views import record_ops_log
        record_ops_log(level, source, message, detail=detail, operator=operator)
    except Exception:
        pass


def _parse_cpu(v):
    try:
        s = str(v or '0').strip()
        if s.endswith('m'):
            return float(s[:-1]) / 1000.0
        return float(s)
    except Exception:
        return 0.0


def _parse_mem(v):
    try:
        s = str(v or '0').strip()
        units = {'Ki': 1 / 1024 / 1024, 'Mi': 1 / 1024, 'Gi': 1.0, 'Ti': 1024.0,
                 'K': 1 / 1024 / 1024, 'M': 1 / 1024, 'G': 1.0}
        for u, f in units.items():
            if s.endswith(u):
                return float(s[:-len(u)]) * f
        return float(s) / (1024 ** 3)
    except Exception:
        return 0.0


def _check_capacity(task):
    """下发前查询目标集群剩余资源；不可查询时放行并提示"""
    try:
        core = core_v1(task.cluster)
        total_cpu = total_mem = total_gpu = 0.0
        for n in core.list_node().items:
            alloc = n.status.allocatable or {}
            total_cpu += _parse_cpu(alloc.get('cpu'))
            total_mem += _parse_mem(alloc.get('memory'))
            total_gpu += int(alloc.get('nvidia.com/gpu', 0) or 0)
        used_cpu = used_mem = used_gpu = 0.0
        for p in core.list_pod_for_all_namespaces(field_selector='status.phase=Running').items:
            for c in (p.spec.containers or []):
                req = (c.resources.requests or {}) if c.resources else {}
                used_cpu += _parse_cpu(req.get('cpu'))
                used_mem += _parse_mem(req.get('memory'))
                used_gpu += int(req.get('nvidia.com/gpu', 0) or 0)
        need_cpu = _parse_cpu(task.cpu)
        need_mem = _parse_mem(task.memory)
        need_gpu = int(task.gpu or 0)
        shortage = []
        if total_cpu - used_cpu < need_cpu:
            shortage.append('CPU 剩余 %.2f 核，需要 %.2f 核' % (total_cpu - used_cpu, need_cpu))
        if total_mem - used_mem < need_mem:
            shortage.append('内存剩余 %.1f Gi，需要 %.1f Gi' % (total_mem - used_mem, need_mem))
        if need_gpu and total_gpu - used_gpu < need_gpu:
            shortage.append('GPU 剩余 %d 卡，需要 %d 卡' % (total_gpu - used_gpu, need_gpu))
        if shortage:
            return False, '集群资源不足：' + '；'.join(shortage)
        return True, '资源充足（剩余 CPU %.2f 核 / 内存 %.1f Gi / GPU %d 卡）' % (
            total_cpu - used_cpu, total_mem - used_mem, total_gpu - used_gpu)
    except Exception as e:
        logger.warning('资源校验不可用（放行）: %s' % e)
        return True, '资源校验不可用，已放行：%s' % str(e)[:120]


def _task_qs_for(user):
    qs = InferenceTask.objects.all()
    if is_privileged_admin(user) or getattr(user, 'role', '') == 'lead':
        return qs
    uid = getattr(user, 'id', None)
    if not uid:
        return qs.none()
    return qs.filter(owner_user_id=uid)


def _submit(task, request):
    """创建 K8s 资源；失败返回 False 并落库错误"""
    operator = getattr(request.user, 'name', None) or getattr(request.user, 'username', None)
    ok, msg = _check_capacity(task)
    if not ok:
        task.status = 'SUBMIT_ERROR'
        task.error_msg = msg
        task.save()
        _audit('task', '提交推理任务：%s' % task.name, '拦截：%s' % msg, operator, result='失败')
        return False
    try:
        services.ensure_quota(task)
        services.create_resources(task)
        task.status = 'SUBMITTED'
        task.error_msg = ''
        task.save()
        _ops_log('INFO', 'task', '提交推理任务：%s' % task.name,
                 detail='%s %s，镜像 %s，集群 %s' % (
                     task.task_type, task.job_name, task.image, task.cluster or '默认'), operator=operator)
        _audit('task', '提交推理任务：%s' % task.name,
               '%s %s 创建成功，镜像 %s' % (task.task_type, task.job_name, task.image), operator)
        return True
    except Exception as e:
        task.status = 'SUBMIT_ERROR'
        task.error_msg = str(e)[:2000]
        task.save()
        logger.error('推理任务提交失败: %s' % e)
        _audit('task', '提交推理任务：%s' % task.name, '失败：%s' % str(e)[:200], operator, result='失败')
        return False


def _create_task_from_payload(data, user, cluster_norm=None, namespace_norm=None):
    command = data.get('command')
    if isinstance(command, (list, dict)):
        command = json.dumps(command)
    args = data.get('args')
    if isinstance(args, (list, dict)):
        args = json.dumps(args)
    env_vars = data.get('env_vars')
    if isinstance(env_vars, dict):
        env_vars = json.dumps(env_vars)
    node_selector = data.get('node_selector')
    if isinstance(node_selector, dict):
        node_selector = json.dumps(node_selector)
    task_type = (data.get('task_type') or 'SERVICE').upper()
    if task_type not in ('SERVICE', 'BATCH'):
        task_type = 'SERVICE'
    if cluster_norm is None or namespace_norm is None:
        cluster_norm, namespace_norm = normalize_target(data.get('cluster'), data.get('namespace'))
    user_display = getattr(user, 'name', None) or getattr(user, 'username', None)
    owner = data.get('owner') or user_display
    if not is_privileged_admin(user):
        owner = user_display or owner
    owner_user = user if getattr(user, 'id', None) else None
    return InferenceTask.objects.create(
        name=(data.get('name') or '').strip(),
        cluster=cluster_norm,
        task_type=task_type,
        namespace=namespace_norm,
        image=(data.get('image') or '').strip(),
        command=command,
        args=args,
        env_vars=env_vars,
        cpu=data.get('cpu', '1'),
        memory=data.get('memory', '2Gi'),
        gpu=int(data.get('gpu', 0) or 0),
        gpu_node_id=data.get('gpu_node_id') or None,
        node_selector=node_selector,
        replicas=int(data.get('replicas', 1) or 1),
        service_port=int(data.get('service_port', 80) or 80),
        timeout_seconds=int(data.get('timeout_seconds', 3600) or 3600),
        image_pull_secret=(data.get('image_pull_secret') or '').strip() or None,
        owner=owner,
        owner_user=owner_user,
        probe_port=(int(data.get('probe_port')) if data.get('probe_port') else None),
        probe_path=data.get('probe_path') or '/healthz',
    )


class InferenceTaskView(APIView):
    """推理任务：GET 列表 / POST 提交（SERVICE=Deployment+NodePort，BATCH=Job）"""
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        from django.db.models import Count
        search = request.query_params.get('keyword')
        status = request.query_params.get('status')
        base_qs = _task_qs_for(request.user)
        stats = {r['status']: r['c'] for r in base_qs.order_by().values('status').annotate(c=Count('pk'))}
        qs = base_qs
        if search:
            qs = qs.filter(name__icontains=search)
        if status:
            # ACTIVE = 前端「运行中」筛选口径（已提交 / 排队 / 运行）
            if status == 'ACTIVE':
                qs = qs.filter(status__in=['SUBMITTED', 'RUNNING', 'PENDING'])
            else:
                qs = qs.filter(status=status)
        paginator = MyPageNumberPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        ser = InferenceTaskSerializer(page, many=True)
        data = paginator.get_paginated_response(ser.data).data
        data['stats'] = stats
        return APIResponse(data=data)

    def post(self, request, *args, **kwargs):
        data = request.data
        name = (data.get('name') or '').strip()
        image = (data.get('image') or '').strip()
        if not name:
            return APIResponse(errcode=4001, errmsg='任务名称不能为空')
        if not image:
            return APIResponse(errcode=4001, errmsg='镜像地址不能为空')
        ok, errmsg, cluster, namespace = check_cluster_namespace_permission(
            request.user, data.get('cluster'), data.get('namespace'), 'inference'
        )
        if not ok:
            return APIResponse(errcode=403 if '格式不合法' not in errmsg else 400, errmsg=errmsg)
        # 集群必须可用，不再回退默认集群（空值仅兼容旧调用）
        if cluster:
            try:
                core_v1(cluster).list_namespace(limit=1)
            except Exception as e:
                return APIResponse(errcode=4090, errmsg='目标集群不可用（%s）：%s' % (cluster, str(e)[:160]))
        task = _create_task_from_payload(data, request.user, cluster_norm=cluster, namespace_norm=namespace)
        submitted = _submit(task, request)
        task.refresh_from_db()
        payload = InferenceTaskSerializer(task).data
        payload['submitted'] = bool(submitted)
        if not submitted:
            return APIResponse(
                data=payload,
                errcode=4091,
                errmsg=task.error_msg or '任务记录已创建，但 K8s 下发失败',
            )
        return APIResponse(data=payload)


class InferenceTaskDetailView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        try:
            services.sync_status(task)
        except Exception as e:
            logger.warning('同步任务状态失败: %s' % e)
        task.refresh_from_db()
        return APIResponse(data=InferenceTaskSerializer(task).data)


class InferenceTaskStopView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def post(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        ok, errmsg, _, _ = check_cluster_namespace_permission(
            request.user, task.cluster, task.namespace, 'inference'
        )
        if not ok:
            return APIResponse(errcode=403, errmsg=errmsg)
        operator = getattr(request.user, 'name', None) or getattr(request.user, 'username', None)
        try:
            services.delete_resources(task)
            from django.utils import timezone as _tz
            task.status = 'STOPPED'
            if not task.finished_at:
                task.finished_at = _tz.now()
            task.save()
            _ops_log('WARN', 'task', '停止推理任务：%s' % task.name, operator=operator)
            _audit('task', '停止推理任务：%s' % task.name, '资源已删除', operator)
            return APIResponse(data=InferenceTaskSerializer(task).data)
        except Exception as e:
            _audit('task', '停止推理任务：%s' % task.name, '失败：%s' % str(e)[:200], operator, result='失败')
            return APIResponse(errcode=5001, errmsg='停止失败: %s' % str(e))


class InferenceTaskLogsView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        pod_name = task.pod_name or services.get_pod_name(task)
        if not pod_name:
            return APIResponse(data={'pod_name': '-', 'log': '任务尚未产生 Pod，或 Pod 已结束。'})
        try:
            log = core_v1(task.cluster).read_namespaced_pod_log(
                name=pod_name, namespace=task.namespace, tail_lines=300)
            return APIResponse(data={'pod_name': pod_name, 'log': log or '（暂无日志）'})
        except Exception as e:
            msg = str(e)
            if 'waiting to start' in msg or 'is waiting to start' in msg:
                hint = ('容器还没启动，暂时没有日志。\n\n'
                        '失败原因：%s\n\n'
                        '排障建议：看下方「事件」里的 Warning 记录（镜像拉取、命令缺失、权限等），'
                        '修正镜像/命令后点「重跑」。' % ((task.failure_reason or task.error_msg or '未知')[:500]))
                return APIResponse(data={'pod_name': pod_name, 'log': hint})
            logger.warning('读取任务 %s 日志失败: %s' % (task.id, msg[:200]))
            return APIResponse(data={'pod_name': pod_name, 'log': '日志读取失败：%s' % msg[:200]})


class InferenceTaskEventsView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        return APIResponse(data={'events': services.list_events(task)})


class InferenceTaskRerunView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def post(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        ok, errmsg, cluster_norm, ns_norm = check_cluster_namespace_permission(
            request.user, task.cluster, task.namespace, 'inference'
        )
        if not ok:
            return APIResponse(errcode=403, errmsg=errmsg)
        data = {
            'name': (task.name + '-retry')[:120],
            'cluster': cluster_norm,
            'task_type': task.task_type,
            'namespace': ns_norm,
            'image': task.image,
            'command': task.command,
            'args': task.args,
            'env_vars': task.env_vars,
            'cpu': task.cpu,
            'memory': task.memory,
            'gpu': task.gpu,
            'node_selector': task.node_selector,
            'replicas': task.replicas,
            'service_port': task.service_port,
            'timeout_seconds': task.timeout_seconds,
            'image_pull_secret': task.image_pull_secret,
            'owner': task.owner,
            'probe_port': task.probe_port,
            'probe_path': task.probe_path,
        }
        new_task = _create_task_from_payload(data, request.user, cluster_norm=cluster_norm, namespace_norm=ns_norm)
        submitted = _submit(new_task, request)
        new_task.refresh_from_db()
        payload = InferenceTaskSerializer(new_task).data
        payload['submitted'] = bool(submitted)
        if not submitted:
            return APIResponse(
                data=payload,
                errcode=4091,
                errmsg=new_task.error_msg or '任务记录已创建，但 K8s 下发失败',
            )
        return APIResponse(data=payload)


class InferenceTaskRenameView(APIView):
    """任务改名：只改平台显示名，不动 K8s 资源（job_name / service_name 保持不变）"""
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def post(self, request, pk, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=pk).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        name = (request.data.get('name') or '').strip()
        if not name:
            return APIResponse(errcode=4001, errmsg='任务名称不能为空')
        if len(name) > 120:
            return APIResponse(errcode=4001, errmsg='任务名称最多 120 个字符')
        old = task.name
        if name != old:
            task.name = name
            task.save(update_fields=['name', 'updated_at'])
            operator = getattr(request.user, 'name', None) or getattr(request.user, 'username', None)
            _audit('task', '推理任务改名：%s' % old,
                   '改为：%s（K8s 资源不变：%s）' % (name, task.job_name or '-'), operator)
            _ops_log('INFO', 'task', '推理任务改名：%s → %s' % (old, name), operator=operator)
        return APIResponse(data=InferenceTaskSerializer(task).data)


class InferenceTaskUsageView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        task = _task_qs_for(request.user).filter(id=kwargs.get('pk')).first()
        if not task:
            return APIResponse(errcode=404, errmsg='任务不存在')
        pod_name = task.pod_name or services.get_pod_name(task)
        if not pod_name:
            return APIResponse(errcode=404, errmsg='未找到 Pod')
        try:
            pod = core_v1(task.cluster).read_namespaced_pod(name=pod_name, namespace=task.namespace)
            containers = [{'name': c.name, 'image': c.image, 'ready': c.ready,
                           'restart_count': c.restart_count}
                          for c in (pod.status.container_statuses or [])]
            resources = [{'name': c.name,
                          'requests': c.resources.requests if c.resources else {},
                          'limits': c.resources.limits if c.resources else {}}
                         for c in (pod.spec.containers or [])]
            return APIResponse(data={
                'pod_name': pod_name,
                'node': pod.spec.node_name,
                'phase': pod.status.phase,
                'host_ip': pod.status.host_ip,
                'pod_ip': pod.status.pod_ip,
                'containers': containers,
                'resources': resources,
            })
        except Exception as e:
            return APIResponse(errcode=5001, errmsg='获取资源占用失败: %s' % str(e))


class InferenceMetaView(APIView):
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    def get(self, request, *args, **kwargs):
        import os
        scope = allowed_scopes_for_user(request.user, 'inference')
        images = set()
        k8s_namespaces = set()
        clusters = []
        base = os.getenv('KUBECONFIG_DIR', '/root/.kube/clusters')
        try:
            for fn in os.listdir(base):
                if fn.endswith('.yaml') and not fn.startswith('.'):
                    clusters.append(fn[:-5])
        except Exception:
            pass

        if not scope['is_admin'] and not scope['all_clusters']:
            if clusters:
                clusters = [c for c in clusters if c in scope['clusters']]
            else:
                clusters = sorted(scope['clusters'])

        has_any_access = scope['is_admin'] or scope['all_clusters'] or bool(scope['clusters'])
        has_ns_access = scope['is_admin'] or scope['all_namespaces'] or bool(scope['namespaces'])

        if has_any_access and has_ns_access:
            try:
                core = core_v1(None)
                for n in core.list_namespace().items:
                    k8s_namespaces.add(n.metadata.name)
                for p in core.list_pod_for_all_namespaces().items:
                    p_ns = getattr(p.metadata, 'namespace', '') or ''
                    if not scope['is_admin']:
                        if p_ns in SYSTEM_NAMESPACES:
                            continue
                        if not scope['all_namespaces'] and p_ns not in scope['namespaces']:
                            continue
                    for c in (p.spec.containers or []):
                        if c.image:
                            images.add(c.image)
            except Exception:
                pass

        if scope['is_admin']:
            namespaces = set(k8s_namespaces) or {'default'}
        elif not has_any_access or not has_ns_access:
            namespaces = set()
        elif scope['all_namespaces']:
            namespaces = {ns for ns in k8s_namespaces if ns not in SYSTEM_NAMESPACES} or {'default'}
        else:
            if k8s_namespaces:
                namespaces = (k8s_namespaces & scope['namespaces']) - SYSTEM_NAMESPACES
            else:
                namespaces = set(scope['namespaces']) - SYSTEM_NAMESPACES

        task_names = []
        task_images = []
        try:
            user_tasks = _task_qs_for(request.user)
            task_names = list(user_tasks.exclude(name__isnull=True).exclude(name='')
                              .values_list('name', flat=True).distinct()[:300])
            task_images = list(user_tasks.exclude(image__isnull=True).exclude(image='')
                               .values_list('image', flat=True).distinct()[:300])
        except Exception:
            pass
        for img in task_images:
            images.add(img)
        return APIResponse(data={
            'namespaces': sorted(namespaces),
            'images': sorted(images),
            'task_names': task_names,
            'task_images': sorted(set(task_images)),
            'clusters': sorted(clusters),
        })


class ClusterScopeView(APIView):
    """超管专属：用户集群/命名空间授权管理"""
    authentication_classes = [MyAuthentication]
    permission_classes = [MyPermission]

    @staticmethod
    def _serialize(s):
        return {
            'id': s.id,
            'user_id': s.user_id,
            'username': getattr(s.user, 'username', ''),
            'user_name': getattr(s.user, 'name', ''),
            'cluster': s.cluster,
            'namespace': s.namespace,
            'allow_inference': s.allow_inference,
            'allow_release': s.allow_release,
            'allow_workflow': s.allow_workflow,
            'created_at': s.created_at.strftime('%Y-%m-%d %H:%M:%S') if s.created_at else '',
        }

    def get(self, request, *args, **kwargs):
        if not is_privileged_admin(request.user):
            return APIResponse(errcode=403, errmsg='仅超级管理员可查看集群命名空间授权')
        qs = UserClusterScope.objects.select_related('user').order_by('-id')
        uid = request.query_params.get('user_id')
        if uid:
            qs = qs.filter(user_id=uid)
        rows = [self._serialize(s) for s in qs]
        return APIResponse(data={'results': rows, 'count': len(rows)})

    def post(self, request, *args, **kwargs):
        if not is_privileged_admin(request.user):
            return APIResponse(errcode=403, errmsg='仅超级管理员可配置集群命名空间授权')
        from apps.account.models import User
        data = request.data
        uid = data.get('user_id')
        username = (data.get('username') or '').strip()
        target_user = None
        if uid:
            target_user = User.objects.filter(id=uid).first()
        elif username:
            target_user = User.objects.filter(username=username).first()
        if not target_user:
            return APIResponse(errcode=404, errmsg='目标用户不存在')

        cluster_norm = (data.get('cluster') or '*').strip() or '*'
        raw_ns = (data.get('namespace') or '').strip()
        if not raw_ns:
            return APIResponse(errcode=400, errmsg='命名空间不能为空')
        if raw_ns == '*':
            ns_norm = '*'
        else:
            try:
                _, ns_norm = normalize_target(cluster_norm, raw_ns)
            except ValueError as e:
                return APIResponse(errcode=400, errmsg=str(e))
            if ns_norm in SYSTEM_NAMESPACES:
                return APIResponse(errcode=400, errmsg='禁止授权系统命名空间：%s' % ns_norm)

        scope, _ = UserClusterScope.objects.update_or_create(
            user=target_user,
            cluster=cluster_norm,
            namespace=ns_norm,
            defaults={
                'allow_inference': bool(data.get('allow_inference', True)),
                'allow_release': bool(data.get('allow_release', False)),
                'allow_workflow': bool(data.get('allow_workflow', False)),
            },
        )
        return APIResponse(data=self._serialize(scope))

    def delete(self, request, *args, **kwargs):
        if not is_privileged_admin(request.user):
            return APIResponse(errcode=403, errmsg='仅超级管理员可删除集群命名空间授权')
        sid = request.query_params.get('id') or request.data.get('id')
        if sid:
            deleted, _ = UserClusterScope.objects.filter(id=sid).delete()
        else:
            uid = request.query_params.get('user_id') or request.data.get('user_id')
            cluster = (request.query_params.get('cluster') or request.data.get('cluster') or '').strip()
            namespace = (request.query_params.get('namespace') or request.data.get('namespace') or '').strip()
            if not (uid and namespace):
                return APIResponse(errcode=400, errmsg='缺少授权记录 id 或 (user_id, namespace)')
            qs = UserClusterScope.objects.filter(user_id=uid, namespace=namespace)
            if cluster:
                qs = qs.filter(cluster=cluster)
            deleted, _ = qs.delete()
        if not deleted:
            return APIResponse(errcode=404, errmsg='授权记录不存在')
        return APIResponse(data={'deleted': True})
