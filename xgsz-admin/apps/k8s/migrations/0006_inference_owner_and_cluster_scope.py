# -*- coding: utf-8 -*-
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('k8s', '0005_inference_task_timings'),
        ('account', '0007_alter_user_role_choices'),
    ]

    operations = [
        migrations.AddField(
            model_name='inferencetask',
            name='owner_user',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='inference_tasks',
                to=settings.AUTH_USER_MODEL,
                verbose_name='归属用户',
            ),
        ),
        migrations.CreateModel(
            name='UserClusterScope',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('cluster', models.CharField(default='*', max_length=64, verbose_name='集群（*表示全部）')),
                ('namespace', models.CharField(max_length=64, verbose_name='命名空间（*表示非系统空间）')),
                ('allow_inference', models.BooleanField(default=True, verbose_name='允许推理任务')),
                ('allow_release', models.BooleanField(default=False, verbose_name='允许发布部署')),
                ('allow_workflow', models.BooleanField(default=False, verbose_name='允许K8s编排')),
                ('created_at', models.DateTimeField(auto_now_add=True, verbose_name='创建时间')),
                ('user', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='cluster_scopes',
                    to=settings.AUTH_USER_MODEL,
                    verbose_name='用户',
                )),
            ],
            options={
                'verbose_name': '用户集群命名空间授权',
                'verbose_name_plural': '用户集群命名空间授权',
                'db_table': 'k8s_user_cluster_scope',
            },
        ),
        migrations.AlterUniqueTogether(
            name='userclusterscope',
            unique_together={('user', 'cluster', 'namespace')},
        ),
    ]
