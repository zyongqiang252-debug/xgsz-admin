# -*- coding: utf-8 -*-
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('ops', '0011_notification_read'),
        ('account', '0007_alter_user_role_choices'),
    ]

    operations = [
        migrations.AddField(
            model_name='releaseorder',
            name='creator_user',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='release_orders',
                to=settings.AUTH_USER_MODEL,
                verbose_name='创建用户',
            ),
        ),
        migrations.AddField(
            model_name='releaseorder',
            name='active_op_id',
            field=models.CharField(blank=True, max_length=64, null=True, verbose_name='当前操作标识'),
        ),
        migrations.CreateModel(
            name='WorkloadReleaseLock',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('cluster', models.CharField(max_length=64, verbose_name='集群')),
                ('namespace', models.CharField(max_length=64, verbose_name='命名空间')),
                ('deployment', models.CharField(max_length=128, verbose_name='Deployment')),
                ('op_id', models.CharField(max_length=64, unique=True, verbose_name='操作标识')),
                ('action', models.CharField(default='execute', max_length=16, verbose_name='操作类型')),
                ('locked_by', models.CharField(blank=True, max_length=64, null=True, verbose_name='持锁人')),
                ('locked_at', models.DateTimeField(auto_now_add=True, verbose_name='加锁时间')),
                ('expires_at', models.DateTimeField(verbose_name='锁过期时间')),
                ('release_order', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='workload_locks',
                    to='ops.releaseorder',
                )),
            ],
            options={
                'verbose_name': '工作负载发布锁',
                'verbose_name_plural': '工作负载发布锁',
                'db_table': 'ops_workload_release_lock',
            },
        ),
        migrations.AlterUniqueTogether(
            name='workloadreleaselock',
            unique_together={('cluster', 'namespace', 'deployment')},
        ),
    ]
