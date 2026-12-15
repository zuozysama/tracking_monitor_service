import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from threading import Event, Timer
from types import SimpleNamespace
from unittest.mock import Mock, patch

from rich.console import Console

from clients.media_client import MediaClient
from clients.media_recording import DualVideoRecorder
from clients.media_routing import FRONT_CHANNEL, REAR_CHANNEL, channel_from_relative_bearing, select_evidence_channel
from config.settings import load_settings
from domain.models import TaskContext, EndCondition, StreamMediaParam, LinkageParam
from domain.enums import TaskType, TaskStatus
from services.collaboration_service import CollaborationService
from utils.time_utils import utc_now


class DualMediaTests(unittest.TestCase):
    def test_half_circle_boundaries(self):
        for angle, channel in [(0,FRONT_CHANNEL),(89.99,FRONT_CHANNEL),(90,REAR_CHANNEL),(180,REAR_CHANNEL),(269.99,REAR_CHANNEL),(270,FRONT_CHANNEL),(359.99,FRONT_CHANNEL),(-1,FRONT_CHANNEL)]:
            with self.subTest(angle=angle):
                self.assertEqual(channel_from_relative_bearing(angle),channel)

    def test_selection_uses_ship_heading_not_target_heading_or_planning_bearing(self):
        own=SimpleNamespace(longitude=120.,latitude=30.,heading_deg=0.)
        target=SimpleNamespace(longitude=120.,latitude=30.01,heading=180.,relative_bearing_deg=180.)
        self.assertEqual(select_evidence_channel(own,target),FRONT_CHANNEL)
        own.heading_deg=180.
        self.assertEqual(select_evidence_channel(own,target),REAR_CHANNEL)

    def test_unknown_or_coincident_position_does_not_guess_channel(self):
        own=SimpleNamespace(longitude=120.,latitude=30.,heading_deg=0.)
        for target in [None,SimpleNamespace(longitude=None,latitude=30.),SimpleNamespace(longitude=120.,latitude=30.)]:
            self.assertIsNone(select_evidence_channel(own,target))

    def test_dual_addresses_use_independent_environment_and_legacy_is_separate(self):
        client=MediaClient()
        with patch.dict(os.environ,{'MEDIA_RTSP_URL':'rtsp://legacy',
                                  'MEDIA_FRONT_RTSP_URL':'rtsp://front/live/chn=3',
                                  'MEDIA_REAR_RTSP_URL':'rtsp://rear/live/chn=3'}):
            self.assertTrue(client.dual_stream_enabled())
            self.assertEqual(client._resolve_stream_url(FRONT_CHANNEL),'rtsp://front/live/chn=3')
            self.assertEqual(client._resolve_stream_url(REAR_CHANNEL),'rtsp://rear/live/chn=3')
            self.assertEqual(client._resolve_stream_url(),'rtsp://legacy')
            self.assertIsNone(client._resolve_stream_url('unknown'))

    def test_configuration_preserves_legacy_and_adds_media_fields(self):
        from config.settings import ExternalServiceEndpointConfig
        with patch.dict(os.environ,{'EXTERNAL_MEDIA_FRONT_RTSP_URL':'rtsp://ignored-front',
                                  'EXTERNAL_MEDIA_REAR_RTSP_URL':'rtsp://ignored-rear',
                                  'EXTERNAL_MEDIA_RTSP_URL':'rtsp://legacy-config'}):
            cfg=load_settings()
        self.assertIsInstance(cfg.external_services.media,ExternalServiceEndpointConfig)
        self.assertEqual(cfg.external_services.media.rtsp_url,'rtsp://legacy-config')
        self.assertEqual(set(type(cfg.external_services.media).model_fields),{'mode','base_url','timeout_sec','rtsp_url','front_rtsp_url','rear_rtsp_url','output_dir','download_max_concurrent'})
        self.assertNotIn('selected_media_channel_id',TaskContext.model_fields)

    def test_photo_uses_selected_url_and_returns_actual_channel(self):
        client=MediaClient();commands=[]
        with tempfile.TemporaryDirectory() as temp:
            def fake(cmd,timeout_sec=30):
                commands.append(cmd);Path(cmd[-1]).write_bytes(b'jpeg');return True,''
            with patch.dict(os.environ,{'MEDIA_FRONT_RTSP_URL':'rtsp://front/live/chn=3'}), patch.object(client,'_task_output_dir',return_value=Path(temp)),patch.object(client,'_run_ffmpeg',side_effect=fake):
                result=client.capture_photo('task',channel_id=FRONT_CHANNEL)
            self.assertTrue(result['success'])
            self.assertEqual(result['channel_id'],FRONT_CHANNEL)
            self.assertEqual(commands[0][commands[0].index('-i')+1],'rtsp://front/live/chn=3')
            self.assertIn(FRONT_CHANNEL,result['file_path'])

    def test_http_media_request_contract_is_unchanged(self):
        client=MediaClient()
        cfg=SimpleNamespace(mode='http',base_url='http://media',timeout_sec=3)
        with patch.object(client,'_cfg',return_value=cfg),patch.object(client,'_mode',return_value='http'),patch('clients.media_client.http_post_json',return_value={'success':True}) as post:
            self.assertFalse(client.dual_stream_enabled())
            client.record_video('task',5)
            self.assertEqual(post.call_args.kwargs['payload'],{'task_id':'task','duration_sec':5,'target_width':None,'target_height':None})

    def test_real_subprocess_is_gracefully_finalized_on_switch(self):
        stop=Event()
        with tempfile.TemporaryDirectory() as temp:
            output=Path(temp)/'finished.txt'
            cmd=[sys.executable,'-u','-c','import sys,pathlib; line=sys.stdin.readline(); pathlib.Path(sys.argv[1]).write_text(line.strip())',str(output)]
            timer=Timer(.2,stop.set);timer.start()
            try: ok,error=MediaClient._run_segment(cmd,stop,5)
            finally: timer.join()
            self.assertTrue(ok,error)
            self.assertEqual(output.read_text(),'q')

    def test_cancelled_recording_never_starts_a_process(self):
        stop=Event();stop.set()
        with patch('clients.media_client.subprocess.Popen') as popen:
            self.assertFalse(MediaClient._run_segment(['ffmpeg'],stop,5)[0]);popen.assert_not_called()

    def test_video_segment_stops_on_switch_then_starts_other_channel(self):
        started=Event();results=[]
        def record(task_id,duration_sec,channel_id=None,stop_event=None):
            started.set();stop_event.wait(3);return {'success':True,'channel_id':'wrong'}
        manager=DualVideoRecorder(SimpleNamespace(record_video=record))
        self.assertTrue(manager.start_if_due('task',FRONT_CHANNEL,301,10,60,None,results.append))
        self.assertTrue(started.wait(1))
        manager.reconcile('task',REAR_CHANNEL,301)
        manager._segments['task'].thread.join(2)
        self.assertEqual(results[0]['channel_id'],FRONT_CHANNEL)
        self.assertEqual(results[0]['target_batch_no'],301)
        started.clear()
        self.assertTrue(manager.start_if_due('task',REAR_CHANNEL,301,10,60,None,results.append))
        self.assertTrue(started.wait(1));manager.stop_task('task')
        self.assertEqual(results[1]['channel_id'],REAR_CHANNEL)
        self.assertNotIn('task',manager._segments)

    def test_same_channel_has_one_recorder_and_preserves_interval(self):
        started=Event()
        def record(*args,stop_event=None,**kwargs):
            started.set();stop_event.wait(2);return {'success':True}
        manager=DualVideoRecorder(SimpleNamespace(record_video=record))
        try:
            self.assertTrue(manager.start_if_due('task',FRONT_CHANNEL,1,10,60,None,lambda r:None));self.assertTrue(started.wait(1))
            self.assertFalse(manager.start_if_due('task',FRONT_CHANNEL,1,10,60,None,lambda r:None))
            manager._segments['task'].stop.set();manager._segments['task'].thread.join(2)
            self.assertFalse(manager.start_if_due('task',FRONT_CHANNEL,1,10,60,None,lambda r:None))
        finally: manager.stop_all()

    @staticmethod
    def task():
        now=utc_now()
        return TaskContext(task_id='dual-test',task_type=TaskType.ESCORT,end_condition=EndCondition(),create_time=now,update_time=now,status=TaskStatus.RUNNING,current_target_batch_no=301,optronic_open_confirmed=True,linkage_param=LinkageParam(enable_optical=True,enable_evidence=False),stream_media_param=StreamMediaParam(photo_enabled=True,photo_interval_sec=5))

    def test_photo_preserves_optical_gate_and_existing_evidence_flag_behavior(self):
        service=CollaborationService();task=self.task()
        with patch('services.collaboration_service.media_client') as media,patch('services.collaboration_service.dual_video_recorder'),patch.object(service,'_select_evidence_channel',return_value=REAR_CHANNEL),patch.object(service,'_publish_dds') as publish:
            media.dual_stream_enabled.return_value=True
            media.capture_photo.return_value={'success':True,'channel_id':REAR_CHANNEL}
            task.optronic_open_confirmed=False
            service._trigger_media_if_needed(task)
            media.capture_photo.assert_not_called()
            task.optronic_open_confirmed=True
            service._trigger_media_if_needed(task)
            media.capture_photo.assert_called_once_with(task.task_id,channel_id=REAR_CHANNEL)
            payload=publish.call_args.args[1]
            self.assertEqual(payload['channel_id'],REAR_CHANNEL)
            self.assertEqual(payload['target_batch_no'],301)
            self.assertEqual(payload['enable_evidence'],0)
            self.assertEqual(payload['media_event_type'],1)

    def test_photo_interval_and_log_use_request_start(self):
        service = CollaborationService()
        task = self.task()
        task.stream_media_param.photo_interval_sec = 10
        start = datetime(2026, 1, 1, 12, 30, 0, 450000, tzinfo=timezone.utc)
        output = StringIO()
        clock = 0.0
        requests = []

        def capture(task_id):
            nonlocal clock
            requests.append(clock)
            self.assertEqual(output.getvalue().count("拍照请求已发起"), len(requests))
            clock += 2.2
            return {"success": True}

        with (
            patch("services.collaboration_service.media_client") as media,
            patch("services.collaboration_service.utc_now", side_effect=lambda: start + timedelta(seconds=clock)),
            patch("services.collaboration_service.monotonic", side_effect=lambda: clock),
            patch("utils.terminal.console", Console(file=output, width=160)),
            patch.object(service, "_publish_dds"),
        ):
            media.dual_stream_enabled.return_value = False
            media.capture_photo.side_effect = capture
            for clock in (0.0, 9.99, 10.0, 19.99, 20.0):
                service._trigger_media_if_needed(task)

        self.assertEqual(requests, [0.0, 10.0, 20.0])
        self.assertEqual(task.last_photo_time, start + timedelta(seconds=20))
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 6)
        for count, line in enumerate(lines[::2], 1):
            self.assertEqual(line.split()[0], f"12:30:{(count - 1) * 10:02d}")
            self.assertIn(task.task_id, line)
            self.assertIn(f"第{count}次拍照请求", line)
            self.assertIn(f"task={task.task_id} 第{count}次拍照 本地保存未确认", lines[2 * count - 1])

    def test_video_result_uses_segment_target_snapshot_after_live_target_changes(self):
        service=CollaborationService();task=self.task()
        task.stream_media_param=StreamMediaParam(video_enabled=True,video_interval_sec=5,video_duration_sec=10)
        with patch('services.collaboration_service.media_client') as media,patch('services.collaboration_service.dual_video_recorder') as recorder,patch.object(service,'_select_evidence_channel',return_value=FRONT_CHANNEL),patch.object(service,'_publish_dds') as publish:
            media.dual_stream_enabled.return_value=True
            service._trigger_media_if_needed(task)
            callback=recorder.start_if_due.call_args.args[-1]
            task.current_target_batch_no=999
            callback({'success':True,'channel_id':FRONT_CHANNEL})
            payload=publish.call_args.args[1]
            self.assertEqual(payload['target_batch_no'],301)
            self.assertEqual(payload['channel_id'],FRONT_CHANNEL)
            self.assertEqual(payload['media_event_type'],2)

    def test_unknown_channel_does_not_capture_or_use_legacy_source(self):
        service=CollaborationService();task=self.task()
        with patch('services.collaboration_service.media_client') as media,patch('services.collaboration_service.dual_video_recorder'),patch.object(service,'_select_evidence_channel',return_value=None):
            media.dual_stream_enabled.return_value=True
            service._trigger_media_if_needed(task)
            media.capture_photo.assert_not_called();media.record_video.assert_not_called()

    def test_original_running_optical_and_arrival_gates_are_preserved(self):
        for state, optical, arrived, expected in [
            (TaskStatus.RUNNING, True, True, True),
            (TaskStatus.RUNNING, False, True, False),
            (TaskStatus.RUNNING, True, False, False),
            (TaskStatus.COMPLETED, True, True, False),
        ]:
            with self.subTest(state=state, optical=optical, arrived=arrived):
                service=CollaborationService();task=self.task()
                task.status=state;task.linkage_param.enable_optical=optical
                names=['_try_auto_request_manual_selection','_update_manual_selection_timeout',
                       '_try_auto_request_manual_switch','_update_manual_switch_timeout',
                       'report_stage_if_changed','report_plan_if_changed','dispatch_autonomy_if_changed']
                for name in names: setattr(service,name,Mock())
                with patch('services.collaboration_service.media_client') as media, patch('services.collaboration_service.dual_video_recorder'), patch.object(service,'_select_evidence_channel',return_value=FRONT_CHANNEL), patch.object(service,'_check_arrival',return_value=arrived), patch.object(service,'_dispatch_optical_linkage_if_changed') as dispatch, patch.object(service,'_trigger_media_if_needed') as trigger:
                    media.dual_stream_enabled.return_value=True
                    service.handle_tracking_collaboration(task,SimpleNamespace())
                    self.assertEqual(dispatch.called,expected)
                    self.assertEqual(trigger.called,expected)

    def test_subprocess_timeout_is_failure_and_cleans_up(self):
        cmd=[sys.executable,'-u','-c','import sys;sys.stdin.readline()']
        ok,error=MediaClient._run_segment(cmd,Event(),0)
        self.assertFalse(ok)
        self.assertEqual(error,'recording_timeout')

if __name__=='__main__':unittest.main()
