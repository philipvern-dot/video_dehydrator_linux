"""Desktop window. The same jobs as the Windows program, on any Linux desktop."""

from __future__ import annotations

import gc
import html
import math
import os
import queue
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
import webbrowser
from pathlib import Path
from urllib.parse import quote
from urllib.request import Request, urlopen

from PySide6.QtCore import QEvent, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QColor, QIcon, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QListWidget, QMainWindow, QMessageBox, QPlainTextEdit,
    QProgressBar, QPushButton, QScrollArea, QSizePolicy, QSplitter, QTableWidget,
    QTableWidgetItem, QTextBrowser, QVBoxLayout, QWidget,
)

from . import helptext
from .compare import CompareDialog
from .engine import (
    BUDGET_ANCHORS, BUDGET_FACTORS, anchor_budget, app_version, bloat_decision,
    budget_choice_label, budget_pick_pack, bundled_tools, compare_versions,
    LINUX_DOWNLOAD_PREFIX, LINUX_RELEASES, linux_release_asset, linux_release_is_update,
    apply_encode_snapshot, encoder_name, encode_row_snapshot, estimated_savings_bytes, force_convertible, force_video_paths,
    FAULT_ISSUE_URL, fault_issue_request, format_fault_report,
    format_budget_gib, format_byte_size, format_clock, format_eta_text, finish_summary, format_force_report, format_remaining_time,
    format_over_ratio, format_rate,
    lane_bar_text, lane_pass_name, job_view_height,
    is_video_file, FIND_LIMITS, CONTINUOUS_BATCH, CONTINUOUS_INTERVALS,
    FolderWalk, continuous_interval_seconds, format_wait_remaining, issue_key,
    batch_count_text, batch_wall_seconds, delete_targets, encode_cushion_seconds, encode_rate, job_count, live_encode_rate,
    CPU_TARGETS, EncodeAdmission, cpu_target_percent, dynamic_lane_count, processor_layout, split_core_budget, target_core_budget,
    mean_sample, median_sample, merge_skip_row, missing_tools, nearest_budget_anchor,
    make_fault_record, merge_fault,
    over_band_id, over_ratio, pixel_seconds, probe_file, remaining_estimate,
    remembered_skip, recover_unfinished_encodes, recovery_note, remove_kept_original, remove_skip_row,
    scan_limit_reached, set_budget_picks,
    space_saved_bytes, target_kbps, undo_replaced_file,
)
from .recycle import RecycleBook, set_purge_enabled
from .filejob import apply_pass, reset_clock, run_isolated_file
from .store import (
    append_failure_log, failure_log_path, load_settings, read_faults, read_pending, read_skips, save_settings,
    write_faults, write_pending, write_skips,
)

COLUMNS = [
    'File', 'Dimensions', 'Length', 'Size', 'GiB/h', 'Budget', 'Ratio', 'Target',
    'New size', 'Status', 'Space Saved', '~Savings',
]
COLUMN_WIDTHS = {
    'File': 220,
    'Dimensions': 100,
    'Length': 72,
    'Size': 96,
    'GiB/h': 64,
    'Budget': 72,
    'Ratio': 64,
    'Target': 84,
    'New size': 88,
    'Status': 120,
    'Space Saved': 100,
    '~Savings': 88,
}
CONVERTIBLE = ('Bloated', 'Can shrink', 'Failed', 'Skipped', 'Forced')
FOLDER_STATUSES = ('Bloated', 'Can shrink', 'Failed')
SHOW_FILTERS = (
    ('shrink', 'Can shrink'),
    ('bloated', 'Bloated'),
    ('slight', 'Slight'),
    ('heavy', 'Heavy'),
    ('extreme', 'Extreme'),
    ('failed', 'Failed'),
    ('skipped', 'Skipped'),
    ('ready', 'Ready to delete'),
    ('finished', 'Finished'),
)
OVER_COLORS = {
    'slight': ('#dcfce7', '#166534'),
    'heavy': ('#fef9c3', '#854d0e'),
    'extreme': ('#fee2e2', '#991b1b'),
}
ISSUE_URL = 'https://github.com/philipvern-dot/video-dehydrator/issues/new?template=bug_report.yml'
KOFI = 'https://ko-fi.com/philipvern'


def os_label() -> str:
    path = Path('/etc/os-release')
    name = 'Linux'
    if path.is_file():
        text = path.read_text(encoding='utf-8', errors='replace')
        for line in text.splitlines():
            if line.startswith('PRETTY_NAME='):
                name = line.split('=', 1)[1].strip().strip('"')
                break
    return name


class Awake:
    def __init__(self):
        self.proc = None

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        try:
            self.proc = subprocess.Popen(
                ['systemd-inhibit', '--what=idle', '--who=Video Dehydrator',
                 '--why=Video Dehydrator is working', 'sleep', 'infinity'],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError:
            self.proc = None

    def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
        self.proc = None


class ScanWorker(threading.Thread):
    """List files off the window thread.

    Hits are posted on a queue. The window applies them. This is a normal
    Python thread. A Qt thread crashed the interpreter while a scan was
    reading a file name.
    """

    def __init__(self, root, recurse, ffprobe, skips, cancel, limit=0, roots=None, resume=None, blocked=None):
        super().__init__(name='vd-scan', daemon=True)
        self.root = root
        self.recurse = recurse
        self.ffprobe = ffprobe
        self.skips = list(skips)
        self.cancel = cancel
        self.limit = int(limit or 0)
        self.events = queue.Queue()
        if roots is None:
            roots = [root] if str(root or '').strip() else []
        self.walk = FolderWalk(roots, recurse, resume)
        self.blocked = {issue_key(path) for path in (blocked or []) if issue_key(path)}

    def _post(self, kind, *payload):
        self.events.put((kind, payload))

    def _list_dir(self, directory, stats):
        found = []
        try:
            with os.scandir(directory) as scan:
                for entry in scan:
                    try:
                        name = entry.name
                        path = entry.path
                        is_dir = entry.is_dir(follow_symlinks=False)
                        is_file = False if is_dir else entry.is_file(follow_symlinks=False)
                    except OSError:
                        stats['errors'] += 1
                        continue
                    found.append((name, path, is_dir, is_file))
        except OSError:
            stats['errors'] += 1
        return found

    def run(self):
        stats = {'seen': 0, 'hits': 0, 'errors': 0, 'ignored': 0, 'issues': 0, 'cancelled': False}
        walk = self.walk
        try:
            while True:
                if self.cancel.is_set():
                    stats['cancelled'] = True
                    break
                path = walk.next_file(lambda directory: self._list_dir(directory, stats))
                if path is None:
                    break
                if not is_video_file(path):
                    continue
                if issue_key(path) in self.blocked:
                    stats['issues'] += 1
                    continue
                name = os.path.basename(path)
                stats['seen'] += 1
                self._post('progress', stats['seen'], stats['hits'], name)
                try:
                    probe = probe_file(self.ffprobe, path)
                    decision = bloat_decision(probe)
                except Exception:
                    stats['errors'] += 1
                    continue
                kind = decision['decision']
                if kind == 'bloated':
                    status = 'Bloated'
                elif kind == 'shrink':
                    status = 'Can shrink'
                else:
                    if kind == 'within' and 'would not be smaller' in str(decision.get('reason') or ''):
                        stats['marked'] = stats.get('marked', 0) + 1
                    continue
                if remembered_skip(self.skips, path, probe.size_bytes, decision['target_kbps'] or 0):
                    stats['ignored'] += 1
                    continue
                stats['hits'] += 1
                if status == 'Can shrink':
                    stats['shrink'] = stats.get('shrink', 0) + 1
                self._post('hit', row_from_probe(path, probe, decision, status))
                if scan_limit_reached(stats['hits'], self.limit):
                    stats['limited'] = True
                    break
        finally:
            # A stopped scan does not keep its place. The next Optimize starts over.
            if stats.get('cancelled') or walk.finished():
                stats['resume'] = None
            else:
                stats['resume'] = walk.snapshot()
            stats['walk_done'] = stats['resume'] is None and not stats.get('cancelled')
            self._post('done', dict(stats))


def row_from_probe(path, probe, decision, status):
    anchor = nearest_budget_anchor(probe.width, probe.height)
    ratio = over_ratio(decision['gibph'], decision['budget_gibph'])
    return {
        'path': path,
        'name': os.path.basename(path),
        'checked': status in ('Bloated', 'Can shrink', 'Failed', 'Forced'),
        'status': status,
        'width': probe.width,
        'height': probe.height,
        'duration': probe.duration_sec,
        'size': probe.size_bytes,
        'old_bytes': None,
        'gibph': decision['gibph'],
        'budget': decision['budget_gibph'],
        'over': ratio,
        'target': decision['target_kbps'],
        'estimate': decision['estimate_bytes'],
        'estimate_rough': decision['estimate_rough'],
        'video_bitrate': probe.video_bitrate,
        'codec': probe.video_codec,
        'audio': list(probe.audio_codecs),
        'subs': probe.sub_count,
        'reason': decision['reason'],
        'anchor': anchor['id'] if anchor else '',
        'ten_bit': encoder_name(probe) == 'x265_10bit',
        'kept': '',
        'new': '',
        'source': path,
        'pending_id': '',
        'batch': '',
        'probe': probe,
    }


def show_criteria(row) -> list:
    found = []
    status = str(row.get('status') or '')
    band = ''
    if status in ('Bloated', 'Failed'):
        band = over_band_id(row.get('over'))
    if status == 'Can shrink':
        found.append('shrink')
    if status == 'Bloated':
        found.append('bloated')
    if band:
        found.append(band)
    if status == 'Failed':
        found.append('failed')
    if status == 'Skipped':
        found.append('skipped')
    if status == 'Ready to delete':
        found.append('ready')
    if not found:
        found.append('finished')
    return found


class EncodeSlot:
    def __init__(self):
        self.pass_started = time.monotonic()
        self.pass1_sec = 0.0
        self.task = 0
        self.progress_info = None
        self.checking = False
        self.remembered = False
        self.ten_bit = False
        self.pixels = 0.0
        self.live8 = []
        self.live10 = []
        self.file_samples = []
        self.batch_samples = []
        self.shown_at = None
        self.shown_key = ''
        self.percent = 0.0
        self.file_seconds = 0.0
        self.name = ''


class ConvertWorker(threading.Thread):
    """Encode files off the window thread.

    Each file runs in its own Python process. A native crash in that process
    stops the file and the batch keeps going. Progress is posted on a queue.
    The window applies it. This is a normal Python thread. Collection stays
    on the window thread, because a collection from this thread faults.
    """

    def __init__(self, rows, tools, reencode, delete_original, detailed, skips, cancel, force=False, jobs=1, dynamic=False, cpu_target=100, node_cores=None):
        super().__init__(name='vd-convert', daemon=True)
        self.rows = [encode_row_snapshot(row) for row in rows]
        self.events = queue.Queue()
        self.tools = tools
        self.reencode = reencode
        self.delete_original = delete_original
        self.detailed = detailed
        self.skips = list(skips)
        self.cancel = cancel
        self.force = force
        self.jobs = job_count(jobs)
        self.dynamic = bool(dynamic)
        self.cpu_target = cpu_target_percent(cpu_target)
        self._admission = None
        if self.dynamic:
            layout = list(node_cores) if node_cores else processor_layout()
            budget = target_core_budget(sum(layout), self.cpu_target)
            self._admission = EncodeAdmission(split_core_budget(layout, budget))
        self.stop_after = threading.Event()
        self.book = RecycleBook()
        self.batch = uuid.uuid4().hex
        self.saved = 0
        self.file_index = 0
        self.rates8 = []
        self.rates10 = []
        self.ratios = []
        self._tls = threading.local()
        self._state = threading.Lock()
        self._resume = threading.Event()
        self._resume.set()
        self._queue = []
        self._active = 0
        self._finished = 0
        self._stopped = False
        self._running_percents = {}
        self._file_eta = {}
        self._live_slots = []
        self._lanes_paint_at = None
        self._eta_shown_at = None
        self._eta_shown_key = ''

    def _post(self, kind, *payload):
        self.events.put((kind, payload))

    def _post_row(self, row):
        self._post('file', encode_row_snapshot(row))

    def _note_fault(self, kind, source, reason, probe=None, out_probe=None, old_bytes=0, new_bytes=0, old_gibph=None, new_gibph=None, kbps=0, command=None, handbrake_log='', handbrake_code=None):
        record = make_fault_record(
            kind, source, reason, probe=probe, out_probe=out_probe,
            old_bytes=old_bytes, new_bytes=new_bytes, old_gibph=old_gibph, new_gibph=new_gibph,
            kbps=kbps, command=command, handbrake_log=handbrake_log, handbrake_code=handbrake_code,
            jobs=self.jobs, reencode_audio=self.reencode, auto_delete=self.delete_original,
            ffprobe=str(self.tools.get('ffprobe') or ''),
        )
        self._post('fault', record)

    def note_skip(self, source, size_bytes, kbps):
        with self._state:
            self.skips = merge_skip_row(self.skips, source, size_bytes, kbps or 0)

    def note_unskip(self, source):
        with self._state:
            self.skips = remove_skip_row(self.skips, source)

    def note_saved(self, amount):
        try:
            number = int(amount or 0)
        except (TypeError, ValueError):
            return
        if number <= 0:
            return
        with self._state:
            self.saved += number

    def _slot(self) -> EncodeSlot:
        slot = getattr(self._tls, 'slot', None)
        if slot is None:
            slot = EncodeSlot()
            self._tls.slot = slot
        return slot

    def _reset_clock(self):
        reset_clock(self._slot())

    def _add_sample(self, bucket, value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        if number <= 0:
            return
        bucket.append(number)
        del bucket[:-8]

    def _remember_finished(self):
        slot = self._slot()
        if slot.remembered or slot.task < 2 or slot.pass1_sec < 1 or slot.pixels <= 0:
            return
        pass2 = time.monotonic() - slot.pass_started
        if pass2 < 1:
            return
        rate = (slot.pass1_sec + pass2) / slot.pixels
        ratio = pass2 / slot.pass1_sec
        with self._state:
            if slot.ten_bit:
                self._add_sample(self.rates10, rate)
            else:
                self._add_sample(self.rates8, rate)
            self._add_sample(self.ratios, ratio)
        slot.remembered = True

    def _note_pass(self, info):
        apply_pass(self._slot(), info, time.monotonic())

    def _chosen_rate(self, ten):
        slot = self._slot()
        with self._state:
            finished = list(self.rates10 if ten else self.rates8)
        live = 0.0
        part = 0.0
        info = slot.progress_info
        on_last = info and int(info.get('task') or 0) >= int(info.get('tasks') or 0) and slot.task >= 2
        if on_last and ten == slot.ten_bit and not slot.checking:
            part = float(info.get('part') or 0) / 100.0
            live = live_encode_rate(slot.pass1_sec, time.monotonic() - slot.pass_started, part, slot.pixels)
            if live > 0:
                bucket = slot.live10 if ten else slot.live8
                self._add_sample(bucket, live)
                live = median_sample(bucket)
        return encode_rate(live, finished, part)

    def _waiting(self):
        if self.stop_after.is_set():
            return []
        with self._state:
            queued = list(self._queue)
        waiting = []
        for row in queued:
            pixels = pixel_seconds(row.get('width'), row.get('height'), row.get('duration'))
            waiting.append({
                'pixel_seconds': pixels,
                'ten_bit': bool(row.get('ten_bit')),
                'known': pixels > 0,
            })
        return waiting

    def _queued_seconds(self, rate8, rate10):
        cushion = float(encode_cushion_seconds())
        total = 0.0
        for item in self._waiting():
            if not item.get('known'):
                return None
            rate = float(rate10 if item.get('ten_bit') else rate8)
            pixels = float(item.get('pixel_seconds') or 0)
            if rate <= 0 or pixels <= 0 or math.isnan(rate) or math.isinf(rate):
                return None
            total += (pixels * rate) + cushion
        return total

    def _publish_key(self, phase, estimate):
        slot = self._slot()
        task = int((slot.progress_info or {}).get('task') or 0)
        stop = 'stop' if self.stop_after.is_set() else 'run'
        batch = 'ready' if estimate.get('have_batch') else 'wait'
        return f"{phase}|{estimate.get('file_kind')}|{batch}|{stop}|{task}|{slot.name}"

    def _set_progress(self, value, force=False):
        slot = self._slot()
        slot.percent = float(value)
        now = time.monotonic()
        last = getattr(slot, 'paint_at', None)
        if not force and last is not None and (now - last) < 0.5:
            return False
        slot.paint_at = now
        if self.jobs <= 1:
            self._post('progress', value)
            return True
        with self._state:
            self._running_percents[id(slot)] = slot.percent
            if not force and self._lanes_paint_at is not None and (now - self._lanes_paint_at) < 0.5:
                return False
            self._lanes_paint_at = now
        self._emit_lane_bars()
        return True

    def _lane_snapshot(self):
        with self._state:
            slots = list(self._live_slots)
        rows = []
        for item in slots:
            if not item.name:
                continue
            info = item.progress_info or {}
            rows.append({
                'name': item.name,
                'percent': float(item.percent),
                'pass_name': lane_pass_name(info.get('task'), item.checking),
            })
        return rows

    def _emit_lane_bars(self):
        rows = self._lane_snapshot()
        if len(rows) > 1:
            self._post('lanes', rows)
            return
        self._post('lanes', [])
        self._post('progress', rows[0]['percent'] if rows else 0)

    def _window_add(self, bucket, value):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return
        if number <= 0 or math.isnan(number) or math.isinf(number):
            return
        bucket.append(number)
        del bucket[:-160]

    def _emit_eta(self):
        slot = self._slot()
        phase = 'check' if slot.checking else 'encode'
        rate8 = self._chosen_rate(False)
        rate10 = self._chosen_rate(True)
        with self._state:
            ratio = mean_sample(self.ratios)
        solo = self.jobs <= 1
        estimate = remaining_estimate(
            slot.progress_info,
            pass_elapsed_sec=time.monotonic() - slot.pass_started,
            pass1_sec=slot.pass1_sec,
            pass_ratio=ratio,
            rate8=rate8,
            rate10=rate10,
            waiting=self._waiting() if solo else [],
            phase=phase,
        )
        key = self._publish_key(phase, estimate)
        key_changed = key != slot.shown_key
        if key_changed:
            slot.file_samples = []
            slot.batch_samples = []
        if float(estimate.get('file_seconds') or 0) > 0:
            self._window_add(slot.file_samples, estimate['file_seconds'])
        if solo and estimate.get('have_batch') and float(estimate.get('batch_seconds') or 0) > 0:
            self._window_add(slot.batch_samples, estimate['batch_seconds'])
        file_seconds = median_sample(slot.file_samples) or float(estimate.get('file_seconds') or 0)
        slot.file_seconds = file_seconds
        batch_seconds = float(estimate.get('batch_seconds') or 0)
        if solo and estimate.get('have_batch'):
            median_batch = median_sample(slot.batch_samples)
            if median_batch > 0:
                batch_seconds = median_batch
        if solo:
            text = format_eta_text(
                slot.progress_info, estimate.get('file_kind'), file_seconds, batch_seconds, bool(estimate.get('have_batch')),
            )
        else:
            file_bit = format_eta_text(slot.progress_info, estimate.get('file_kind'), file_seconds, 0, False)
            file_bit = file_bit.split('. Estimated time remaining:')[0]
            label = slot.name or 'File'
            with self._state:
                self._file_eta[id(slot)] = (label, file_bit, file_seconds)
                running = [item[2] for item in self._file_eta.values()]
                parts = [f'{item[0]}: {item[1].replace("This file: ", "")}' for item in self._file_eta.values()]
            queued = self._queued_seconds(rate8, rate10)
            have_batch = queued is not None and all(item > 0 for item in running)
            wall = batch_wall_seconds(running, queued or 0, self._share_lanes()) if have_batch else 0
            batch_text = format_remaining_time(wall) if have_batch else 'estimating'
            text = f"{' '.join(parts)}. Estimated time remaining: {batch_text}"
        since = 999.0 if slot.shown_at is None else time.monotonic() - slot.shown_at
        if self.jobs > 1:
            since = 999.0 if self._eta_shown_at is None else time.monotonic() - self._eta_shown_at
        if key_changed or since >= 30:
            self._post('eta', text)
            slot.shown_at = time.monotonic()
            slot.shown_key = key
            if self.jobs > 1:
                self._eta_shown_at = slot.shown_at
                self._eta_shown_key = key
            if not key_changed:
                slot.file_samples = []
                slot.batch_samples = []
                if file_seconds > 0:
                    self._window_add(slot.file_samples, file_seconds)
                if solo and estimate.get('have_batch') and batch_seconds > 0:
                    self._window_add(slot.batch_samples, batch_seconds)

    def _share_lanes(self) -> int:
        if not self.dynamic:
            return max(1, self.jobs)
        with self._state:
            running = self._active
        if running < 1:
            running = self.jobs
        return max(1, running)

    def _take_row(self):
        while True:
            if self.cancel.is_set():
                return None
            taken = None
            started = 0
            with self._state:
                if self.stop_after.is_set():
                    self._stopped = True
                    if self._active == 0:
                        return None
                elif self._queue:
                    if self._admission is None:
                        self._active += 1
                        self.file_index += 1
                        started = self.file_index
                        taken = self._queue.pop(0)
                    else:
                        head = self._queue[0]
                        key = id(head)
                        node = self._admission.try_admit(key, self._admission.threads_for(head.get('width'), head.get('height')))
                        if node is not None:
                            self._queue.pop(0)
                            self._active += 1
                            self.file_index += 1
                            started = self.file_index
                            taken = head
                            _node, threads = self._admission.running[key]
                            self._tls.pool = threads
                            self._tls.node = node
                            self._tls.admit_key = key
                elif self._active == 0:
                    return None
            if taken is not None:
                self._post('batch', started, len(self.rows))
                return taken
            self._resume.wait(0.2)
            self._resume.clear()

    def _finish_active(self):
        key = getattr(self._tls, 'admit_key', None)
        with self._state:
            if self._admission is not None and key is not None:
                self._admission.release(key)
            self._active = max(0, self._active - 1)
            self._finished += 1
            self._running_percents.pop(id(self._slot()), None)
            self._file_eta.pop(id(self._slot()), None)
        self._tls.admit_key = None
        self._resume.set()

    def run(self):
        failed = False
        try:
            self._run_lanes()
        except Exception as exc:
            failed = True
            self._post('activity', f'Convert stopped. {exc}', 'err')
        self._post('eta', '')
        self._post('done', {
            'book': self.book,
            'skips': list(self.skips),
            'saved': self.saved,
            'cancelled': self.cancel.is_set() or failed,
            'stopped_after': self._stopped and not self.cancel.is_set() and not failed,
            'batch': self.batch,
            'summary': finish_summary(self.rows, self.saved),
        })

    def _run_lanes(self):
        if self.dynamic:
            lanes = dynamic_lane_count(len(self.rows), sum(self._admission.capacity))
        else:
            lanes = job_count(self.jobs)
            if len(self.rows) <= 1:
                lanes = 1
            elif lanes > len(self.rows):
                lanes = len(self.rows)
        self.jobs = lanes
        with self._state:
            self.file_index = 0
            self._queue = list(self.rows)
            self._active = 0
            self._finished = 0
            self._stopped = False
            self._running_percents = {}
            self._file_eta = {}
        if self.dynamic:
            self._post('activity', f'Dynamic encode batch jobs is on at {self.cpu_target}% CPU use. Small pictures use 3 threads, 720p uses 4, and 1080p or larger uses 8.', 'text')
        elif lanes > 1:
            self._post('activity', f'Parallel jobs is {lanes}. Up to {lanes} files encode at the same time.', 'text')

        def work(node):
            slot = EncodeSlot()
            self._tls.slot = slot
            self._tls.node = node
            with self._state:
                self._live_slots.append(slot)
            try:
                while True:
                    row = self._take_row()
                    if row is None:
                        return
                    requeued = False
                    try:
                        requeued = self.convert_row(row) == 'requeue'
                    finally:
                        slot.name = ''
                        slot.checking = False
                        if not requeued:
                            self._finish_active()
                        self._set_progress(0, force=True)
            finally:
                with self._state:
                    if slot in self._live_slots:
                        self._live_slots.remove(slot)
                self._set_progress(0, force=True)

        if lanes == 1:
            work(0)
        else:
            threads = [threading.Thread(target=work, args=(node,), name=f'vd-encode-{node}') for node in range(lanes)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

    def _pool_size(self) -> int:
        if self.dynamic:
            return int(getattr(self._tls, 'pool', 0) or 0)
        return 8 if self.jobs >= 2 else 0

    def _start_line(self, verb, name) -> str:
        if not self.dynamic:
            return f'{verb} {name}.'
        return f'{verb} {name}. {self._pool_size()} threads.'

    def _settle_pool(self, row, probe):
        if self._admission is None:
            return None
        need = self._admission.threads_for(probe.width, probe.height)
        key = getattr(self._tls, 'admit_key', None)
        if need == int(getattr(self._tls, 'pool', 0) or 0):
            return None
        with self._state:
            node = self._admission.resize(key, need)
            if node is None:
                self._queue.insert(0, row)
                self._active = max(0, self._active - 1)
                self.file_index = max(0, self.file_index - 1)
                self._tls.admit_key = None
                self._resume.set()
                return 'requeue'
            _node, threads = self._admission.running[key]
            self._tls.pool = threads
            self._tls.node = node
        self._resume.set()
        return None

    def _restore_status(self, row, previous):
        if previous in ('Failed', 'Skipped', 'Can shrink', 'Forced'):
            row['status'] = previous
        else:
            row['status'] = 'Bloated'
        row['checked'] = True

    def convert_row(self, row):
        return run_isolated_file(self, row)

class ForceWorker(threading.Thread):
    """Walk a manual folder off the window thread.

    Progress is posted on a queue. This is a normal Python thread.
    """

    def __init__(self, path, recurse, probe_files, ffprobe, cancel):
        super().__init__(name='vd-force', daemon=True)
        self.path = path
        self.recurse = recurse
        self.probe_files = probe_files
        self.ffprobe = ffprobe
        self.cancel = cancel
        self.events = queue.Queue()

    def _post(self, kind, *payload):
        self.events.put((kind, payload))

    def run(self):
        files = []
        try:
            paths = force_video_paths(self.path, self.recurse)
        except Exception as exc:
            self._post('done', {'cancelled': False, 'files': [], 'error': str(exc)})
            return
        for index, file_path in enumerate(paths, 1):
            if self.cancel.is_set():
                self._post('done', {'cancelled': True, 'files': files})
                return
            name = os.path.basename(file_path)
            self._post('reading', index, name)
            if not self.probe_files:
                try:
                    size = os.path.getsize(file_path)
                except OSError:
                    size = 0
                files.append({
                    'path': file_path, 'name': name, 'can_convert': True, 'reason': '',
                    'width': 0, 'height': 0, 'duration': 0, 'size': size, 'estimate': None,
                    'estimate_rough': False, 'ten_bit': False, 'target': 0, 'gibph': None,
                    'budget': None, 'over': None, 'video_bitrate': 0, 'codec': '', 'anchor': '',
                    'probe': None, 'decision': '',
                })
                continue
            try:
                probe = probe_file(self.ffprobe, file_path)
                decision = bloat_decision(probe)
                anchor = nearest_budget_anchor(probe.width, probe.height)
                files.append({
                    'path': file_path,
                    'name': name,
                    'can_convert': force_convertible(decision),
                    'reason': decision.get('reason') or '',
                    'width': probe.width,
                    'height': probe.height,
                    'duration': probe.duration_sec,
                    'size': probe.size_bytes,
                    'estimate': decision.get('estimate_bytes'),
                    'estimate_rough': decision.get('estimate_rough'),
                    'ten_bit': encoder_name(probe) == 'x265_10bit',
                    'target': decision.get('target_kbps') or 0,
                    'gibph': decision.get('gibph'),
                    'budget': decision.get('budget_gibph'),
                    'over': over_ratio(decision.get('gibph'), decision.get('budget_gibph')),
                    'video_bitrate': probe.video_bitrate,
                    'codec': probe.video_codec,
                    'anchor': anchor['id'] if anchor else '',
                    'probe': probe,
                    'decision': decision.get('decision') or '',
                })
            except Exception as exc:
                files.append({
                    'path': file_path, 'name': name, 'can_convert': False, 'reason': str(exc),
                    'width': 0, 'height': 0, 'duration': 0, 'size': 0, 'estimate': None,
                    'estimate_rough': False, 'ten_bit': False, 'target': 0, 'gibph': None,
                    'budget': None, 'over': None, 'video_bitrate': 0, 'codec': '', 'anchor': '',
                    'probe': None, 'decision': 'error',
                })
        self._post('done', {'cancelled': False, 'files': files})


def _check_mark_path() -> str:
    folder = Path(tempfile.gettempdir()) / 'video-dehydrator'
    folder.mkdir(exist_ok=True)
    path = folder / 'check-v2.png'
    pix = QPixmap(18, 18)
    pix.fill(Qt.transparent)
    painter = QPainter(pix)
    pen = QPen(QColor('#ffffff'))
    pen.setWidth(3)
    pen.setCapStyle(Qt.RoundCap)
    painter.setPen(pen)
    painter.drawLine(4, 10, 8, 14)
    painter.drawLine(8, 14, 15, 4)
    painter.end()
    pix.save(str(path), 'PNG')
    return str(path).replace('\\', '/')


def indicator_style() -> str:
    mark = _check_mark_path()
    return f'''
    QCheckBox {{
        spacing: 8px;
    }}
    QCheckBox::indicator, QTableWidget::indicator {{
        width: 18px;
        height: 18px;
        border: 2px solid #111827;
        border-radius: 3px;
        background: #ffffff;
        image: none;
    }}
    QCheckBox::indicator:hover, QTableWidget::indicator:hover {{
        border: 2px solid #1d4ed8;
        background: #dbeafe;
    }}
    QCheckBox::indicator:checked, QTableWidget::indicator:checked {{
        background: #111827;
        border: 2px solid #111827;
        image: url("{mark}");
    }}
    QCheckBox::indicator:checked:hover, QTableWidget::indicator:checked:hover {{
        background: #1e3a8a;
        border: 2px solid #1e3a8a;
        image: url("{mark}");
    }}
    QCheckBox::indicator:disabled, QTableWidget::indicator:disabled {{
        background: #e5e7eb;
        border: 2px solid #64748b;
        image: none;
    }}
    QCheckBox::indicator:checked:disabled, QTableWidget::indicator:checked:disabled {{
        background: #334155;
        border: 2px solid #334155;
        image: url("{mark}");
    }}
    '''


def control_style() -> str:
    return '''
    QPushButton {
        background: #f8fafc;
        color: #111827;
        border: 1px solid #64748b;
        border-bottom: 3px solid #334155;
        border-radius: 6px;
        padding: 5px 12px;
    }
    QPushButton:hover { background: #e2e8f0; }
    QPushButton:pressed {
        background: #cbd5e1;
        border-bottom: 1px solid #334155;
        margin-top: 2px;
        padding-top: 7px;
        padding-bottom: 3px;
    }
    QPushButton:disabled {
        color: #94a3b8;
        background: #e5e7eb;
        border: 1px solid #cbd5e1;
        border-bottom: 3px solid #cbd5e1;
    }
    QPushButton#faultButton:enabled {
        background: #b91c1c;
        color: #ffffff;
        border: 1px solid #7f1d1d;
        border-bottom: 3px solid #7f1d1d;
        font-weight: 700;
    }
    QPushButton#faultButton:enabled:hover { background: #991b1b; }
    QPushButton#faultButton:enabled:pressed {
        background: #7f1d1d;
        border-bottom: 1px solid #7f1d1d;
    }
    ''' + indicator_style()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('Video Dehydrator')
        self.resize(1120, 900)
        icon = bundled_tools()['root'] / 'vd-icon.png'
        if icon.is_file():
            self.setWindowIcon(QIcon(str(icon)))
        self.tools = bundled_tools()
        self.settings = load_settings()
        set_budget_picks(str(self.settings.get('budgets') or ''))
        self.rows = []
        self.pending = read_pending()
        self.skips = read_skips()
        self.work = 'idle'
        self.continuous_run = False
        self.continuous_resume = None
        self._wait_deadline = 0
        self._failure_log_noted = False
        self.cancel = threading.Event()
        self.worker = None
        self._wait_clock = QTimer(self)
        self._wait_clock.setInterval(1000)
        self._wait_clock.timeout.connect(self._show_wait_status)
        self._convert_timer = QTimer(self)
        self._convert_timer.setInterval(50)
        self._convert_timer.timeout.connect(self._drain_convert_events)
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(50)
        self._scan_timer.timeout.connect(self._drain_scan_events)
        self._scan_draining = False
        self.awake = Awake()
        self.loading = True
        self.saved_bytes = 0
        self.update_offer = None
        self._update_started = False
        self.faults = read_faults()
        self.show_filters = {key: False for key, _label in SHOW_FILTERS}
        self._sort_desc = {6: True, 10: True, 11: True}
        self._split_ready = False
        self._default_table = 0
        set_purge_enabled(bool(self.settings.get('purgeRecycle')))
        self._build()
        self._load_pending_rows()
        self.loading = False
        if self.continuous.isChecked() and self.shutdown.isChecked():
            self.shutdown.setChecked(False)
        self._refresh()
        missing = missing_tools()
        if missing:
            self.log('These tools need to be in the tools folder:\n' + '\n'.join(missing), 'err')
        else:
            self.log('Ready. Choose a folder, then click Scan.', 'text')
            self.log('Scan lists videos that are too big for their picture size. The Budgets row starts on Recommended.', 'text')
            if self.continuous.isChecked():
                self.log('Continuous is on. Add folders under that box, then click Optimize.', 'text')
        self._refresh_fault_button()
        self.status.setText('Ready')
        self._install_window_gc()

    def _install_window_gc(self):
        # Automatic collection runs on whichever thread is executing Python.
        # From an encode lane, that walk faults inside a PySide object.
        # This timer is owned by the window, so collection stays here.
        gc.disable()
        gc.collect()
        self._gc_timer = QTimer(self)
        self._gc_timer.setInterval(5000)
        self._gc_timer.timeout.connect(self._collect_garbage)
        self._gc_timer.start()

    def _collect_garbage(self):
        gc.collect()

    def _build(self):
        page = QWidget()
        page.setStyleSheet('background:#eef1f4; color:#111827;' + control_style())
        self.setCentralWidget(page)
        root = QVBoxLayout(page)
        root.setContentsMargins(16, 12, 16, 12)
        header = QLabel('Video Dehydrator')
        header.setStyleSheet('font-size:22px; font-weight:700;')
        version = QLabel(app_version())
        version.setStyleSheet('color:#4b5563;')
        self.check_update = QPushButton('Check for updates')
        self.update_button = QPushButton('Update')
        self.update_button.setEnabled(False)
        self.donate = QPushButton('Donate')
        self.report = QPushButton('Report a bug')
        self.fault_button = QPushButton('Faulty source file')
        self.fault_button.setObjectName('faultButton')
        self.fault_button.setEnabled(False)
        self.check_update.clicked.connect(self.check_for_updates)
        self.update_button.clicked.connect(self.install_update)
        self.donate.clicked.connect(lambda: self.open_url(KOFI))
        self.report.clicked.connect(self.report_bug)
        self.fault_button.clicked.connect(self.show_faults)
        top = QHBoxLayout()
        top.addWidget(header)
        top.addStretch(1)
        top.addWidget(self.fault_button)
        top.addWidget(self.check_update)
        top.addWidget(self.update_button)
        top.addWidget(self.donate)
        top.addWidget(self.report)
        top.addWidget(version)
        root.addLayout(top)

        self.folder = QLineEdit(str(self.settings.get('folder') or ''))
        browse = QPushButton('Browse')
        browse.clicked.connect(self.browse)
        self.subfolders = QCheckBox('Include subfolders')
        self.subfolders.setChecked(bool(self.settings.get('includeSubfolders', True)))
        self.folder_pick = QComboBox()
        self.folder_pick.addItem('All folders')
        self.select_folder = QPushButton('Select folder')
        self.select_folder.clicked.connect(self.apply_folder)
        self.over_pick = QComboBox()
        self.over_pick.addItems(['All overages', 'Slight', 'Heavy', 'Extreme'])
        self.select_over = QPushButton('Select overage')
        self.select_over.clicked.connect(self.apply_over)
        folder_row = QHBoxLayout()
        folder_row.addWidget(self.folder, 1)
        folder_row.addWidget(browse)
        folder_row.addWidget(self.subfolders)
        root.addLayout(folder_row)
        pick_row = QHBoxLayout()
        pick_row.addWidget(self.folder_pick, 1)
        pick_row.addWidget(self.select_folder)
        pick_row.addWidget(self.over_pick)
        pick_row.addWidget(self.select_over)
        self.select_all = QPushButton('Select all')
        self.select_none = QPushButton('Deselect all')
        self.clear_button = QPushButton('Clear')
        self.show_button = QPushButton('Showing all')
        self.select_shown = QPushButton('Select shown')
        self.select_all.clicked.connect(lambda: self.set_checks(True))
        self.select_none.clicked.connect(lambda: self.set_checks(False))
        self.clear_button.clicked.connect(self.clear_rows)
        self.show_button.clicked.connect(self.open_show_filter)
        self.select_shown.clicked.connect(self.select_shown_files)
        pick_row.addWidget(self.select_all)
        pick_row.addWidget(self.select_none)
        pick_row.addWidget(self.clear_button)
        root.addLayout(pick_row)
        show_row = QHBoxLayout()
        show_row.addWidget(self.show_button)
        show_row.addWidget(self.select_shown)
        show_row.addStretch(1)
        root.addLayout(show_row)

        self.table = QTableWidget(0, len(COLUMNS))
        self.table.setHorizontalHeaderLabels(COLUMNS)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideRight)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Interactive)
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(48)
        header.setSectionsMovable(True)
        header.setFirstSectionMovable(False)
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.itemChanged.connect(self.on_item_changed)
        self.table.itemSelectionChanged.connect(self._on_selection)
        header.sectionClicked.connect(self.sort_column)
        header.sectionMoved.connect(self._column_moved)
        header.sectionResized.connect(self._column_resized)
        self._width_timer = QTimer(self)
        self._width_timer.setSingleShot(True)
        self._width_timer.setInterval(400)
        self._width_timer.timeout.connect(self.persist)
        self._restore_columns()
        self._restore_column_widths()

        options_page = QWidget()
        options_layout = QVBoxLayout(options_page)
        options_layout.setContentsMargins(0, 0, 0, 0)
        self.auto = QCheckBox('Delete originals automatically')
        self.auto.setChecked(bool(self.settings.get('autoDelete')))
        self.recycle = QCheckBox('Clear the drive recycle copy')
        self.recycle.setChecked(bool(self.settings.get('purgeRecycle')))
        self.reencode = QCheckBox('Re-encode audio that cannot be copied')
        self.reencode.setChecked(bool(self.settings.get('reencodeAudio')))
        self.detailed = QCheckBox('Show detailed activity')
        self.detailed.setChecked(bool(self.settings.get('detailed')))
        self.shutdown = QCheckBox('Shutdown computer upon completion')
        self.shutdown.setChecked(bool(self.settings.get('shutdown')))
        self.continuous = QCheckBox('Continuous')
        self.continuous.setChecked(bool(self.settings.get('continuous')))
        self.auto.toggled.connect(self.on_auto)
        self.recycle.toggled.connect(self.on_recycle)
        for box in (self.reencode, self.detailed, self.shutdown, self.subfolders):
            box.toggled.connect(self.persist)
        self.continuous.toggled.connect(self._continuous_toggled)
        for box in (self.auto, self.recycle, self.reencode, self.detailed, self.shutdown, self.continuous):
            options_layout.addWidget(box)
        self.continuous_panel = QWidget()
        panel = QVBoxLayout(self.continuous_panel)
        panel.setContentsMargins(22, 0, 0, 0)
        interval_row = QHBoxLayout()
        interval_label = QLabel('Rescan')
        self.interval_box = QComboBox()
        for key, label, _seconds in CONTINUOUS_INTERVALS:
            self.interval_box.addItem(label, key)
        saved_interval = str(self.settings.get('continuousInterval') or '24h')
        interval_index = self.interval_box.findData(saved_interval)
        self.interval_box.setCurrentIndex(interval_index if interval_index >= 0 else self.interval_box.findData('24h'))
        self.interval_box.currentIndexChanged.connect(self.persist)
        interval_row.addWidget(interval_label)
        interval_row.addWidget(self.interval_box)
        interval_row.addStretch(1)
        panel.addLayout(interval_row)
        self.folder_list = QListWidget()
        self.folder_list.setSelectionMode(QAbstractItemView.ExtendedSelection)
        for folder in self.settings.get('continuousFolders') or []:
            self.folder_list.addItem(str(folder))
        self.folder_list.setMinimumHeight(72)
        self.folder_list.setMaximumHeight(140)
        folder_buttons = QHBoxLayout()
        self.add_folder_button = QPushButton('Add folder')
        self.remove_folder_button = QPushButton('Remove')
        self.add_folder_button.clicked.connect(self._add_continuous_folder)
        self.remove_folder_button.clicked.connect(self._remove_continuous_folder)
        folder_buttons.addWidget(self.add_folder_button)
        folder_buttons.addWidget(self.remove_folder_button)
        folder_buttons.addStretch(1)
        panel.addWidget(self.folder_list)
        panel.addLayout(folder_buttons)
        options_layout.addWidget(self.continuous_panel)
        budget_row = QHBoxLayout()
        self.budget_boxes = {}
        picks = {}
        for part in str(self.settings.get('budgets') or '').split(';'):
            if '=' in part:
                key, value = part.split('=', 1)
                picks[key] = value
        for anchor in BUDGET_ANCHORS:
            label = QLabel(anchor['name'])
            label.setStyleSheet(f"color:{anchor['color']}; font-weight:600;")
            box = QComboBox()
            for factor in BUDGET_FACTORS:
                box.addItem(budget_choice_label(anchor, factor['id']), factor['id'])
            current = picks.get(anchor['id'], 'recommended')
            index = box.findData(current)
            if index < 0:
                index = box.findData('recommended')
            self.budget_boxes[anchor['id']] = box
            box.blockSignals(True)
            if index >= 0:
                box.setCurrentIndex(index)
            box.blockSignals(False)
            box.currentIndexChanged.connect(self.on_budget)
            budget_row.addWidget(label)
            budget_row.addWidget(box)
        self.clear_skips_button = QPushButton('Clear skips')
        self.clear_skips_button.clicked.connect(self.clear_skips)
        self.clear_issues_button = QPushButton('Clear issues')
        self.clear_issues_button.clicked.connect(self.clear_issues)
        budget_row.addStretch(1)
        budget_row.addWidget(self.clear_issues_button)
        budget_row.addWidget(self.clear_skips_button)
        options_layout.addLayout(budget_row)
        self.options_scroll = QScrollArea()
        self.options_scroll.setWidgetResizable(True)
        self.options_scroll.setFrameShape(QFrame.NoFrame)
        self.options_scroll.setWidget(options_page)
        self.options_scroll.setMinimumHeight(96)
        self.options_scroll.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._apply_continuous_panel()

        actions = QHBoxLayout()
        self.scan_button = QPushButton('Scan')
        self.convert_button = QPushButton('Optimize')
        self.cancel_button = QPushButton('Cancel')
        self.compare_button = QPushButton('Compare')
        self.undo_button = QPushButton('Undo')
        self.delete_button = QPushButton('Delete originals')
        self.help_button = QPushButton('How this works')
        self.scan_button.clicked.connect(self.scan)
        self.convert_button.clicked.connect(self.convert)
        self.cancel_button.clicked.connect(self.request_cancel)
        self.compare_button.clicked.connect(self.compare)
        self.undo_button.clicked.connect(self.undo)
        self.delete_button.clicked.connect(self.delete_originals)
        self.help_button.clicked.connect(lambda: self.show_help(''))
        for button in (self.scan_button, self.convert_button, self.cancel_button, self.compare_button, self.undo_button, self.delete_button, self.help_button):
            actions.addWidget(button)
        self.savings = QLabel('')
        actions.addStretch(1)
        actions.addWidget(self.savings)
        actions_wrap = QWidget()
        actions_wrap.setLayout(actions)
        batch = QHBoxLayout()
        self.stop_after_button = QPushButton('Stop after current file')
        self.continue_button = QPushButton('Continue')
        self.force_button = QPushButton('Manual')
        self.stop_after_button.clicked.connect(self.request_stop_after)
        self.continue_button.clicked.connect(self.request_continue)
        self.force_button.clicked.connect(self.start_force)
        batch.addWidget(self.stop_after_button)
        batch.addWidget(self.continue_button)
        batch.addWidget(self.force_button)
        batch.addStretch(1)
        self.jobs_box = QComboBox()
        for count in range(1, 7):
            self.jobs_box.addItem(str(count), count)
        saved_jobs = job_count(self.settings.get('jobs') or 1)
        jobs_index = self.jobs_box.findData(saved_jobs)
        self.jobs_box.setCurrentIndex(jobs_index if jobs_index >= 0 else 0)
        self.jobs_box.currentIndexChanged.connect(self.persist)
        jobs_tip = (
            'How many files encode at the same time. Each file uses about 8 cores.\n\n'
            '1 is right for most computers.\n'
            '2 needs about 16 cores, in two groups of 8.\n'
            '3 needs about 24 cores.\n'
            '4 needs about 32 cores.\n'
            '5 needs about 40 cores.\n'
            '6 needs about 48 cores.\n\n'
            'On fewer cores the files share the processor and the batch does not finish sooner. '
            'On a laptop, leave this at 1 unless it is plugged in.'
        )
        jobs_label = QLabel('Parallel jobs')
        jobs_label.setToolTip(jobs_tip)
        self.jobs_box.setToolTip(jobs_tip)
        self.dynamic_jobs = QCheckBox('Dynamic encode batch jobs')
        dynamic_tip = (
            'Size each encode from the picture, and run as many files as fit.\n\n'
            'A small picture uses 3 threads, 720p uses 4, and 1080p or larger uses 8.\n'
            'CPU use is how much of this computer those threads may fill.\n'
            '100% still leaves one or two cores free so the system can keep running.\n\n'
            'Parallel jobs is not used while this is on. Leave it off on a laptop that should stay at one file.'
        )
        self.dynamic_jobs.setToolTip(dynamic_tip)
        self.dynamic_jobs.setChecked(bool(self.settings.get('dynamicJobs')))
        self.dynamic_jobs.stateChanged.connect(self._dynamic_changed)
        self.cpu_use = QComboBox()
        for percent in CPU_TARGETS:
            self.cpu_use.addItem(f'{percent}%', percent)
        saved_cpu = cpu_target_percent(self.settings.get('cpuTarget') or 100)
        cpu_index = self.cpu_use.findData(saved_cpu)
        self.cpu_use.setCurrentIndex(cpu_index if cpu_index >= 0 else self.cpu_use.count() - 1)
        self.cpu_use.currentIndexChanged.connect(self.persist)
        cpu_tip = (
            'How much of this computer Dynamic encode batch jobs may use.\n\n'
            '25%, 50%, 75%, and 95% are shares of the safe amount.\n'
            '100% is that safe amount. It still leaves one or two cores free.'
        )
        self.cpu_use.setToolTip(cpu_tip)
        cpu_label = QLabel('CPU use')
        cpu_label.setToolTip(cpu_tip)
        self.cpu_label = cpu_label
        self.find_box = QComboBox()
        self.find_box.addItem('All', 0)
        for count in FIND_LIMITS:
            self.find_box.addItem(str(count), count)
        try:
            saved_find = int(self.settings.get('findLimit') or 0)
        except (TypeError, ValueError):
            saved_find = 0
        find_index = self.find_box.findData(saved_find)
        self.find_box.setCurrentIndex(find_index if find_index >= 0 else 0)
        self.find_box.currentIndexChanged.connect(self.persist)
        find_tip = 'Stop scanning after this many files that can be reduced. 500 and 1000 cover a long list. All keeps scanning the whole folder.'
        find_label = QLabel('Find')
        find_label.setToolTip(find_tip)
        self.find_box.setToolTip(find_tip)
        batch.addWidget(jobs_label)
        batch.addWidget(self.jobs_box)
        batch.addWidget(self.dynamic_jobs)
        batch.addWidget(cpu_label)
        batch.addWidget(self.cpu_use)
        batch.addWidget(find_label)
        batch.addWidget(self.find_box)
        batch_wrap = QWidget()
        batch_wrap.setLayout(batch)

        self.activity = QPlainTextEdit()
        self.activity.setReadOnly(True)
        self.activity.setMinimumHeight(48)
        self.activity.setStyleSheet('background:#1c2430; color:#e5e7eb; font-family:monospace;')
        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        lower_layout.addWidget(self.options_scroll)
        lower_layout.addWidget(actions_wrap)
        lower_layout.addWidget(batch_wrap)
        lower_layout.addWidget(self.activity, 1)
        self.splitter = QSplitter(Qt.Vertical)
        self.splitter.addWidget(self.table)
        self.splitter.addWidget(lower)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.splitterMoved.connect(self._split_moved)
        self.split_handle = self.splitter.handle(1)
        self.split_handle.installEventFilter(self)

        self.eta = QLabel('')
        self.eta.setVisible(False)
        self.eta.setWordWrap(True)
        self.batch_count = QLabel('')
        self.batch_count.setVisible(False)
        count_font = self.batch_count.font()
        count_font.setBold(True)
        self.batch_count.setFont(count_font)
        self.job_bars = []
        self.job_host = QWidget()
        self.job_host.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        job_layout = QVBoxLayout(self.job_host)
        job_layout.setContentsMargins(0, 4, 0, 4)
        job_layout.setSpacing(6)
        for _index in range(6):
            self._add_job_bar()
        self.job_scroll = QScrollArea()
        self.job_scroll.setWidgetResizable(True)
        self.job_scroll.setFrameShape(QFrame.NoFrame)
        self.job_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.job_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self.job_scroll.setWidget(self.job_host)
        self.job_scroll.setVisible(False)
        upper = QWidget()
        upper_layout = QVBoxLayout(upper)
        upper_layout.setContentsMargins(0, 0, 0, 0)
        upper_layout.setSpacing(0)
        upper_layout.addWidget(self.splitter, 1)
        upper_layout.addWidget(self.eta)
        upper_layout.addWidget(self.batch_count)
        self.job_splitter = QSplitter(Qt.Vertical)
        self.job_splitter.addWidget(upper)
        self.job_splitter.addWidget(self.job_scroll)
        self.job_splitter.setStretchFactor(0, 1)
        self.job_splitter.setStretchFactor(1, 0)
        self.job_splitter.setChildrenCollapsible(True)
        self.job_splitter.splitterMoved.connect(self._job_split_moved)
        self.job_handle = self.job_splitter.handle(1)
        self.job_handle.setVisible(False)
        self.job_handle.installEventFilter(self)
        self._job_split_ready = False
        root.addWidget(self.job_splitter, 1)
        bottom = QHBoxLayout()
        self.status = QLabel('Ready')
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.progress, 1)
        root.addLayout(bottom)
        self.folder.textChanged.connect(self.persist)
        self.browse_button = browse
        self._install_tips()
        self._update_budget_tips()

    def log(self, text, kind='text'):
        self.activity.appendPlainText(str(text))
        plain = self.activity.toPlainText()
        if len(plain) > 180000:
            self.activity.setPlainText(plain[-120000:])
            bar = self.activity.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _dynamic_changed(self):
        self._refresh()
        self.persist()

    def persist(self):
        if self.loading:
            return
        self.settings.update({
            'folder': self.folder.text().strip(),
            'includeSubfolders': self.subfolders.isChecked(),
            'autoDelete': self.auto.isChecked(),
            'reencodeAudio': self.reencode.isChecked(),
            'detailed': self.detailed.isChecked(),
            'shutdown': self.shutdown.isChecked(),
            'continuous': self.continuous.isChecked(),
            'continuousFolders': self._continuous_folder_list(),
            'continuousInterval': str(self.interval_box.currentData() or '24h'),
            'budgets': budget_pick_pack(),
            'purgeRecycle': self.recycle.isChecked(),
            'jobs': job_count(self.jobs_box.currentData()),
            'dynamicJobs': self.dynamic_jobs.isChecked(),
            'cpuTarget': cpu_target_percent(self.cpu_use.currentData()),
            'findLimit': int(self.find_box.currentData() or 0),
            'listExtra': int(self.settings.get('listExtra') or 0),
            'jobExtra': int(self.settings.get('jobExtra') or 0),
            'columnOrder': self._column_names(),
            'columnWidths': self._column_widths(),
        })
        save_settings(self.settings)

    def _install_tips(self):
        tips = {
            self.folder: 'Folder to scan. Click Browse to choose one.',
            self.savings: 'Current size minus New size, for the checked files. A ~ means the picture rate was missing.',
            self.browse_button: 'Choose the folder to scan.',
            self.subfolders: 'Also scan the folders inside the chosen folder.',
            self.auto: 'Delete each original as soon as the new file checks out. The #recycle copy is removed only when Clear the drive recycle copy is on.',
            self.recycle: 'Remove the matching #recycle copy after a delete. Mute hides the failure window after one time.',
            self.reencode: 'Turn audio that cannot be copied, such as Windows Media Audio, into AAC.',
            self.detailed: 'List each encode step. The percent stays on the bar.',
            self.shutdown: 'Turn the computer off after Optimize finishes. You get one minute to cancel.',
            self.continuous: 'Keep scanning the folders below. Optimize takes 50 files, converts them, then keeps looking. When nothing is left, it waits and scans again. The computer stays on. Closing the window stops it.',
            self.interval_box: 'How long to wait after a full pass finds nothing left to convert. Once a week is 7 days. Once a month is 30 days.',
            self.folder_list: 'Folders Continuous scans, from top to bottom. Include subfolders applies to each one. Scan still uses the folder box at the top.',
            self.add_folder_button: 'Add a folder to the continuous list.',
            self.remove_folder_button: 'Remove the selected folders from the continuous list.',
            self.clear_issues_button: 'Let failed files be scanned again. The failure log stays in app/failure-log.json.',
            self.clear_skips_button: 'Forget files skipped because the new copy was larger. Scan again to list them.',
            self.scan_button: 'List videos that are too big for their picture size.',
            self.convert_button: 'Shrink the checked bloated, can-shrink, failed, and skipped files.',
            self.jobs_box: 'Encode one file, or two files at the same time. Two jobs keep each encode on one processor.',
            self.delete_button: 'Delete the original of the highlighted Ready to delete file, or every checked one.',
            self.force_button: 'Convert a file or folder even when it is under the budget.',
            self.cancel_button: 'Stop the scan or the file that is converting.',
            self.stop_after_button: 'Finish this file, then stop. The rest stay checked.',
            self.continue_button: 'Keep converting the rest of the batch.',
            self.compare_button: 'Play both files side by side. The sound will not stay in sync.',
            self.undo_button: 'Put the last conversion back. The program asks first.',
            self.delete_button: 'Delete the checked originals in .vd-originals. The #recycle copy is removed only when that box is on.',
            self.help_button: 'Open the guide, including how to clear a drive recycle bin by hand.',
            self.check_update: 'Look on GitHub for a newer version.',
            self.donate: 'Free forever. Tips of $5 or more can include a feature suggestion.',
            self.report: 'Open a GitHub bug report with this version filled in.',
            self.fault_button: 'Turns red when a file fails the encode or the end check. Click it to open a GitHub report for that file.',
            self.update_button: 'Download the newer Linux archive and install it. A terminal opens, and this window closes while that runs.',
            self.folder_pick: 'Folders with files to shrink. Pick one for a smaller job.',
            self.select_folder: 'Check the files in this folder and clear the other checks.',
            self.over_pick: 'Slight is under 1.5x, Heavy is under 3x, and Extreme is 3x or more.',
            self.select_over: 'Check this ratio group and clear the other checks.',
            self.select_all: 'Check every shown row.',
            self.select_none: 'Clear every check.',
            self.clear_button: 'Remove scanned files from the list. Files in .vd-originals stay.',
            self.show_button: 'Check a group to show only those rows. Hidden rows stay unchecked.',
            self.select_shown: 'Check the visible rows Optimize can take.',
            self.table: 'Checked rows are ready to shrink. Drag a column edge to change its width. Drag a heading to move that column. The File column stays first.',
            self.split_handle: 'Drag to make the video list taller or shorter. Double-click to put it back.',
            self.activity: 'Saved space, skipped videos, and problems are listed here.',
            self.progress: 'How far the current file has been encoded. The two passes share the bar evenly.',
            self.job_scroll: 'Each file that is encoding has its own bar. The bars change about twice a second.',
            self.job_handle: 'Drag to make the encode bars taller or shorter. Double-click to put them back.',
            self.batch_count: 'How many files in this batch have started.',
            self.eta: 'This file is the encode in progress. Estimated time remaining is the rest of the batch.',
            self.status: 'What the program is doing right now.',
        }
        for widget, text in tips.items():
            widget.setToolTip(text)

    def _update_budget_tips(self):
        for anchor in BUDGET_ANCHORS:
            box = self.budget_boxes[anchor['id']]
            pick = str(box.currentData() or 'recommended')
            numbers = anchor_budget(anchor, pick)
            hevc = format_budget_gib(numbers['hevc_gibph'])
            box.setToolTip(f"{anchor['name']}: {box.currentText()}. Encode at {numbers['kbps']} kbps. HEVC and AV1 use {hevc}.")

    def _column_names(self) -> list:
        header = self.table.horizontalHeader()
        names = []
        for visual in range(header.count()):
            logical = header.logicalIndex(visual)
            if 0 <= logical < len(COLUMNS):
                names.append(COLUMNS[logical])
        return names

    def _restore_columns(self):
        saved = self.settings.get('columnOrder') or []
        if sorted(saved) != sorted(COLUMNS):
            return
        header = self.table.horizontalHeader()
        header.blockSignals(True)
        for visual, name in enumerate(saved):
            logical = COLUMNS.index(name)
            current = header.visualIndex(logical)
            if current != visual:
                header.moveSection(current, visual)
        header.blockSignals(False)

    def _column_widths(self) -> dict:
        header = self.table.horizontalHeader()
        widths = {}
        for logical, name in enumerate(COLUMNS):
            widths[name] = int(header.sectionSize(logical))
        return widths

    def _restore_column_widths(self):
        saved = self.settings.get('columnWidths') or {}
        header = self.table.horizontalHeader()
        header.blockSignals(True)
        for logical, name in enumerate(COLUMNS):
            width = COLUMN_WIDTHS[name]
            custom = saved.get(name)
            if isinstance(custom, int) and 48 <= custom <= 4000:
                width = custom
            header.resizeSection(logical, width)
        header.blockSignals(False)

    def _column_resized(self, _logical, _old, _new):
        if self.loading:
            return
        self._width_timer.start()

    def _column_moved(self, _logical, _old, _new):
        self._skip_sort = True
        if self.loading:
            return
        self.settings['columnOrder'] = self._column_names()
        self.persist()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonDblClick:
            if watched is getattr(self, 'split_handle', None):
                self._reset_split()
                return True
            if watched is getattr(self, 'job_handle', None):
                self._reset_job_split()
                return True
        return super().eventFilter(watched, event)

    def _apply_split(self):
        if not self.splitter.height():
            return
        total = self.splitter.height()
        default_table = max(180, int(total * 0.55))
        self._default_table = default_table
        extra = int(self.settings.get('listExtra') or 0)
        table_h = max(120, min(total - 140, default_table + extra))
        self.splitter.setSizes([table_h, max(140, total - table_h)])
        self._split_ready = True

    def _split_moved(self, _pos, _index):
        if self.loading or not self._split_ready or not self._default_table:
            return
        extra = self.splitter.sizes()[0] - self._default_table
        self.settings['listExtra'] = int(extra)
        self.persist()

    def _reset_split(self):
        self.settings['listExtra'] = 0
        self._split_ready = False
        self._apply_split()
        self.persist()

    def _job_content_height(self) -> int:
        hint = self.job_host.sizeHint().height()
        return hint if hint > 0 else 0

    def _job_row_height(self) -> int:
        if self.job_bars:
            hint = self.job_bars[0][0].sizeHint().height()
            if hint > 0:
                return hint
        return 36

    def _apply_job_split(self):
        if not self.job_scroll.isVisible():
            total = self.job_splitter.height()
            if total > 0:
                self.job_splitter.setSizes([total, 0])
            return
        total = self.job_splitter.height()
        if total < 1:
            return
        content = self._job_content_height()
        row = self._job_row_height()
        extra = int(self.settings.get('jobExtra') or 0)
        view = job_view_height(content, extra, row, 0)
        view = min(view, max(row, total - 180))
        self.job_splitter.setSizes([max(180, total - view), view])
        self._job_split_ready = True

    def _job_split_moved(self, _pos, _index):
        if self.loading or not self._job_split_ready or not self.job_scroll.isVisible():
            return
        content = self._job_content_height()
        row = self._job_row_height()
        default = job_view_height(content, 0, row, 0)
        self.settings['jobExtra'] = int(self.job_splitter.sizes()[1] - default)
        self.persist()

    def _reset_job_split(self):
        self.settings['jobExtra'] = 0
        self._job_split_ready = False
        self._apply_job_split()
        self.persist()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._split_ready:
            QTimer.singleShot(0, self._apply_split)
        QTimer.singleShot(0, self._apply_job_split)
        if not self._update_started:
            self._update_started = True
            QTimer.singleShot(600, self.check_for_updates)

    def on_recycle(self, checked):
        if self.loading:
            return
        set_purge_enabled(bool(checked))
        self.persist()

    def _budget_pack(self) -> str:
        packed = []
        for anchor in BUDGET_ANCHORS:
            box = self.budget_boxes[anchor['id']]
            packed.append(anchor['id'] + '=' + str(box.currentData()))
        return ';'.join(packed)

    def _factor(self, pick) -> float:
        for row in BUDGET_FACTORS:
            if row['id'] == pick:
                return float(row['factor'])
        return 1.0

    def on_budget(self):
        if self.loading:
            return
        previous = budget_pick_pack()
        pack = self._budget_pack()
        if pack == previous:
            return
        old = {}
        new = {}
        for part in previous.split(';'):
            if '=' in part:
                key, value = part.split('=', 1)
                old[key] = value
        for part in pack.split(';'):
            if '=' in part:
                key, value = part.split('=', 1)
                new[key] = value
        tighter = any(self._factor(new.get(key)) < self._factor(old.get(key, 'recommended')) for key in new)
        set_budget_picks(pack)
        self.persist()
        removed = self.reprice_rows()
        self._update_budget_tips()
        notes = []
        for anchor in BUDGET_ANCHORS:
            box = self.budget_boxes[anchor['id']]
            pick = str(box.currentData() or 'recommended')
            was = old.get(anchor['id'], 'recommended')
            if was == pick:
                continue
            numbers = anchor_budget(anchor, pick)
            notes.append(f"{anchor['name']} is {box.currentText()}, encoding at {numbers['kbps']} kbps")
        if removed == 1:
            notes.append('1 file fell under the new budget and left the list')
        elif removed > 1:
            notes.append(f'{removed} files fell under the new budget and left the list')
        if tighter:
            notes.append('Scan again to include files that were under the old budget')
        if notes:
            self.log('. '.join(notes) + '.', 'text')

    def on_auto(self, checked):
        if self.loading:
            return
        if checked and not self.settings.get('autoWarnAccepted'):
            if not self.auto_warn():
                self.auto.blockSignals(True)
                self.auto.setChecked(False)
                self.auto.blockSignals(False)
        self.persist()

    def auto_warn(self) -> bool:
        dialog = QDialog(self)
        dialog.setWindowTitle('Video Dehydrator')
        layout = QVBoxLayout(dialog)
        label = QLabel(
            "Delete originals automatically removes each original as soon as its new file checks out.\n\n"
            "The check looks at size, length, picture size, audio, subtitles, and whether the start and end play. "
            "It does not judge how the picture looks.\n\nAfter the original is deleted, Compare and Undo cannot bring it back."
        )
        label.setWordWrap(True)
        hide = QCheckBox("Don't show this again")
        buttons = QHBoxLayout()
        on = QPushButton('Turn auto on')
        off = QPushButton('Leave it off')
        buttons.addStretch(1)
        buttons.addWidget(on)
        buttons.addWidget(off)
        layout.addWidget(label)
        layout.addWidget(hide)
        layout.addLayout(buttons)
        chosen = {'on': False}
        on.clicked.connect(lambda: (chosen.__setitem__('on', True), dialog.accept()))
        off.clicked.connect(dialog.reject)
        dialog.exec()
        if chosen['on'] and hide.isChecked():
            self.settings['autoWarnAccepted'] = True
        return chosen['on']

    def browse(self):
        path = QFileDialog.getExistingDirectory(self, 'Select folder', self.folder.text())
        if path:
            self.folder.setText(path)

    def row_shown(self, row) -> bool:
        if row.get('status') == 'Forced':
            return True
        if not any(self.show_filters.values()):
            return True
        return any(self.show_filters.get(key) for key in show_criteria(row))

    def shown_rows(self):
        return [row for row in self.rows if self.row_shown(row)]

    def set_checks(self, checked):
        if checked:
            for row in self.shown_rows():
                row['checked'] = True
        else:
            for row in self.rows:
                row['checked'] = False
        self.refill()

    def open_show_filter(self):
        popup = QFrame(self, Qt.Popup)
        layout = QVBoxLayout(popup)
        for key, label in SHOW_FILTERS:
            box = QCheckBox(label)
            box.setChecked(bool(self.show_filters.get(key)))
            box.toggled.connect(lambda checked, key=key: self._toggle_show(key, checked))
            layout.addWidget(box)
        popup.adjustSize()
        popup.move(self.show_button.mapToGlobal(self.show_button.rect().bottomLeft()))
        popup.show()

    def _toggle_show(self, key, checked):
        self.show_filters[key] = bool(checked)
        self.apply_show_filter()

    def apply_show_filter(self):
        for row in self.rows:
            if not self.row_shown(row):
                row['checked'] = False
        names = [label for key, label in SHOW_FILTERS if self.show_filters.get(key)]
        self.show_button.setText('Showing all' if not names else 'Showing ' + ', '.join(names))
        self.refill()

    def select_shown_files(self):
        if self.work != 'idle':
            return
        checked = 0
        for row in self.rows:
            take = self.row_shown(row) and row.get('status') in ('Bloated', 'Can shrink', 'Failed', 'Skipped')
            row['checked'] = bool(take)
            if take:
                checked += 1
        word = 'file' if checked == 1 else 'files'
        self.log(f'Checked {checked} shown {word}. Hidden files stay unchecked.', 'text')
        self.refill()

    def clear_rows(self):
        self.rows = [row for row in self.rows if row.get('pending_id')]
        self.refill()

    def _apply_continuous_panel(self):
        shown = self.continuous.isChecked()
        self.continuous_panel.setVisible(shown)
        if hasattr(self, 'options_scroll'):
            self.options_scroll.setMinimumHeight(240 if shown else 96)

    def _continuous_toggled(self):
        self._apply_continuous_panel()
        if self.continuous.isChecked() and self.shutdown.isChecked():
            self.shutdown.setChecked(False)
        self._refresh()
        self.persist()

    def _continuous_folder_list(self):
        folders = []
        for index in range(self.folder_list.count()):
            text = self.folder_list.item(index).text().strip()
            if text and text not in folders:
                folders.append(text)
        return folders

    def _existing_continuous_folders(self):
        return [path for path in self._continuous_folder_list() if os.path.isdir(path)]

    def _issue_paths(self):
        return [row.get('source') for row in (self.faults or []) if isinstance(row, dict) and row.get('source')]

    def _add_continuous_folder(self):
        if self.work != 'idle':
            return
        current = self.folder_list.currentItem()
        seed = current.text() if current else self.folder.text()
        path = QFileDialog.getExistingDirectory(self, 'Add folder', seed)
        if not path:
            return
        if path not in self._continuous_folder_list():
            self.folder_list.addItem(path)
        self.persist()
        self._refresh()

    def _remove_continuous_folder(self):
        if self.work != 'idle':
            return
        for item in list(self.folder_list.selectedItems()):
            self.folder_list.takeItem(self.folder_list.row(item))
        self.persist()
        self._refresh()

    def _stop_wait_clock(self):
        self._wait_clock.stop()
        self._wait_deadline = 0

    def _end_continuous(self):
        self.continuous_run = False
        self.continuous_resume = None
        self._stop_wait_clock()
        self.work = 'idle'
        self.awake.stop()
        self._refresh()

    def _start_continuous(self):
        if self.work != 'idle':
            return
        folders = self._continuous_folder_list()
        if not folders:
            QMessageBox.warning(self, 'Video Dehydrator', 'Add a folder, then click Optimize.')
            return
        existing = self._existing_continuous_folders()
        if not existing:
            QMessageBox.warning(self, 'Video Dehydrator', 'Choose a folder that exists.')
            return
        if missing_tools():
            QMessageBox.warning(self, 'Video Dehydrator', 'FFmpeg and HandBrake need to be in the tools folder.')
            return
        if not self.auto_ask():
            return
        missing = [path for path in folders if path not in existing]
        self.continuous_run = True
        self.continuous_resume = None
        label = self.interval_box.currentText()
        lowered = label[:1].lower() + label[1:]
        word = 'folder' if len(existing) == 1 else 'folders'
        self.log(
            f'Continuous is on. Each pass takes {CONTINUOUS_BATCH} files from {len(existing)} {word}, then keeps looking. '
            f'When nothing is left, the next scan is {lowered}.',
            'text',
        )
        if missing:
            self.log('Skipping folders that are not there: ' + '; '.join(missing), 'text')
        self._continuous_scan()

    def _continuous_scan(self):
        if not self.continuous_run:
            return
        self.persist()
        self.cancel.clear()
        self.rows = [row for row in self.rows if row.get('pending_id')]
        self.refill()
        self.work = 'scan'
        self.awake.start()
        self.status.setText('Listing videos...')
        resume = self.continuous_resume
        roots = [] if resume else self._existing_continuous_folders()
        self.worker = ScanWorker(
            '', self.subfolders.isChecked(), str(self.tools['ffprobe']), self.skips, self.cancel,
            CONTINUOUS_BATCH, roots=roots, resume=resume, blocked=self._issue_paths(),
        )
        self._scan_timer.start()
        self.worker.start()
        self._refresh()

    def _continuous_after_scan(self, stats):
        if stats.get('cancelled'):
            self._end_continuous()
            self.status.setText('Scan stopped')
            self.log('Scan stopped.', 'text')
            return
        self.continuous_resume = stats.get('resume')
        self._log_scan_notes(stats)
        self.refill()
        chosen = [row for row in self.rows if row.get('checked') and row.get('status') in CONVERTIBLE]
        if chosen:
            found = len(chosen)
            word = 'file' if found == 1 else 'files'
            shrink = int(stats.get('shrink') or 0)
            if self.continuous_resume:
                self.log(f'Found {found} {word}. Converting them, then looking for more.', 'text')
            else:
                self.log(f'Found {found} {word}. Converting them.', 'text')
            if shrink:
                self.log(f'{shrink} of those are under the line, and the picture can still shrink.', 'text')
            self._start_convert(chosen, force=False)
            return
        if self.continuous_resume:
            self.log('No checked files in this batch. Looking further.', 'text')
            self._continuous_scan()
            return
        self._begin_continuous_wait()

    def _begin_continuous_wait(self):
        seconds = continuous_interval_seconds(self.interval_box.currentData())
        self._wait_deadline = time.monotonic() + seconds
        self.work = 'wait'
        self.awake.start()
        label = self.interval_box.currentText()
        lowered = label[:1].lower() + label[1:]
        self.log(f'Nothing left to convert. The next scan is {lowered}.', 'text')
        self._show_wait_status()
        if self.work == 'wait':
            self._wait_clock.start()
        self._refresh()

    def _show_wait_status(self):
        if self.work != 'wait' or not self.continuous_run:
            self._wait_clock.stop()
            return
        left = int(self._wait_deadline - time.monotonic())
        if left <= 0:
            self._wait_clock.stop()
            self.continuous_resume = None
            self.log('Starting the next continuous scan.', 'text')
            self._continuous_scan()
            return
        self.status.setText(f'Next scan in {format_wait_remaining(left)}.')

    def _log_scan_notes(self, stats):
        if stats.get('ignored'):
            self.log(f"{stats['ignored']} files stayed off the list because a smaller copy was not smaller last time.", 'text')
        marked = int(stats.get('marked') or 0)
        if marked == 1:
            self.log('1 file stayed off the list because a new copy would not be smaller.', 'text')
        elif marked > 1:
            self.log(f'{marked} files stayed off the list because a new copy would not be smaller.', 'text')
        issues = int(stats.get('issues') or 0)
        if issues == 1:
            self.log('1 file stayed off the list because it is marked as an issue.', 'text')
        elif issues > 1:
            self.log(f'{issues} files stayed off the list because they are marked as issues.', 'text')

    def scan(self):
        if self.work != 'idle':
            return
        root = self.folder.text().strip()
        if not root or not os.path.isdir(root):
            QMessageBox.warning(self, 'Video Dehydrator', 'Choose a folder that exists.')
            return
        if missing_tools():
            QMessageBox.warning(self, 'Video Dehydrator', 'FFmpeg and HandBrake need to be in the tools folder. Run the installer again if they are missing.')
            return
        self.persist()
        self.rows = [row for row in self.rows if row.get('pending_id')]
        self.refill()
        self.cancel.clear()
        self.work = 'scan'
        self.awake.start()
        self.status.setText('Listing videos...')
        self.worker = ScanWorker(
            root, self.subfolders.isChecked(), str(self.tools['ffprobe']), self.skips, self.cancel,
            int(self.find_box.currentData() or 0), blocked=self._issue_paths(),
        )
        self._scan_timer.start()
        self.worker.start()
        self._refresh()

    def add_hit(self, row):
        self.rows.append(row)
        if self.work != 'scan' or not self.row_shown(row):
            self.refill()
            return
        self.loading = True
        try:
            self.add_table_row(row)
            parent = os.path.dirname(row.get('source') or row['path'])
            if row['status'] in FOLDER_STATUSES and parent and self.folder_pick.findText(parent) < 0:
                self.folder_pick.addItem(parent)
        finally:
            self.loading = False
        self.update_savings()

    def on_scan_progress(self, seen, hits, name):
        self.status.setText(f'Listing videos... {seen} seen, {hits} listed. {name}')

    def scan_finished(self, stats):
        if self.continuous_run:
            self._continuous_after_scan(stats)
            return
        self.work = 'idle'
        self.awake.stop()
        if stats.get('cancelled'):
            self.status.setText('Scan stopped')
            self.log('Scan stopped.', 'text')
        else:
            shrink = int(stats.get('shrink') or 0)
            self.status.setText(f"Scan finished. {stats['hits']} files can be optimized.")
            self.log(f"Scan finished. {stats['seen']} videos seen, {stats['hits']} listed.", 'ok')
            if shrink:
                self.log(f'{shrink} of those are under the line, and the picture can still shrink.', 'text')
            self._log_scan_notes(stats)
            if stats.get('limited'):
                found = int(stats.get('hits') or 0)
                word = 'file' if found == 1 else 'files'
                self.log(f'Stopped scanning after {found} {word} that can be reduced.', 'text')
        self.refill()

    def auto_ask(self) -> bool:
        if not self.auto.isChecked() or self.settings.get('autoAsk') is False:
            return True
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle('Video Dehydrator')
        box.setText(
            "Auto is on.\n\nAfter each file checks out, its original is deleted. The new file stays in the original's place. "
            "There will be nothing left to compare. The #recycle copy is removed only when Clear the drive recycle copy is on. "
            "The .plexignore from that convert is removed when it only hides the holding folder."
        )
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
        box.button(QMessageBox.Yes).setText('Convert')
        box.button(QMessageBox.Cancel).setText('Cancel')
        box.setDefaultButton(QMessageBox.Yes)
        hide = QCheckBox('Stop asking')
        hide.setToolTip('Stop opening this warning. Cancel leaves it on.')
        box.setCheckBox(hide)
        box.setWindowModality(Qt.ApplicationModal)
        box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
        self.status.setText('Answer the question to start Optimize.')
        self.log('Answer the question to start Optimize.', 'text')
        box.show()
        box.raise_()
        box.activateWindow()
        answer = box.exec()
        if answer != QMessageBox.Yes:
            self.status.setText('Optimize did not start.')
            self.log('Optimize did not start.', 'text')
            return False
        if hide.isChecked():
            self.settings['autoAsk'] = False
            self.persist()
        return True

    def convert(self):
        if self.work != 'idle':
            return
        if self.continuous.isChecked():
            self._start_continuous()
            return
        chosen = [row for row in self.rows if row['checked'] and row['status'] in CONVERTIBLE]
        if not chosen:
            self.status.setText('Check a file, then click Optimize.')
            return
        if missing_tools():
            QMessageBox.warning(self, 'Video Dehydrator', 'FFmpeg and HandBrake need to be in the tools folder.')
            return
        if not self.auto_ask():
            return
        self._start_convert(chosen, force=False)

    def _start_convert(self, chosen, force):
        self.persist()
        self.cancel.clear()
        self.work = 'encode'
        self.awake.start()
        self.saved_bytes = 0
        self.set_eta('')
        if self.shutdown.isChecked():
            self.log('The computer will shut down when this convert finishes.', 'text')
        self._scan_timer.stop()
        self.worker = ConvertWorker(
            chosen, self.tools, self.reencode.isChecked(), self.auto.isChecked(),
            self.detailed.isChecked(), self.skips, self.cancel, force=force,
            jobs=job_count(self.jobs_box.currentData()),
            dynamic=self.dynamic_jobs.isChecked(),
            cpu_target=cpu_target_percent(self.cpu_use.currentData()),
        )
        self.worker.start()
        self._convert_timer.start()
        self.set_lanes([])
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self.status.setText('Converting...')
        self._refresh()

    def _set_single_progress(self, value):
        if self.job_host.isVisible():
            return
        self.progress.setVisible(True)
        self.progress.setValue(max(0, min(100, int(value))))

    def _add_job_bar(self):
        row = QWidget()
        row_layout = QVBoxLayout(row)
        row_layout.setContentsMargins(0, 0, 0, 0)
        row_layout.setSpacing(2)
        label = QLabel('')
        label.setMinimumWidth(0)
        bar = QProgressBar()
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setTextVisible(False)
        bar.setFixedHeight(8)
        row_layout.addWidget(label)
        row_layout.addWidget(bar)
        row.setVisible(False)
        self.job_host.layout().addWidget(row)
        self.job_bars.append((row, label, bar))

    def set_lanes(self, rows):
        if self.work != 'encode':
            rows = []
        rows = list(rows or [])
        while len(self.job_bars) < len(rows):
            self._add_job_bar()
        multi = len(rows) > 1
        self.job_scroll.setVisible(multi)
        self.job_handle.setVisible(multi)
        self.progress.setVisible(not multi)
        if multi:
            self.job_scroll.setMinimumHeight(self._job_row_height())
            QTimer.singleShot(0, self._apply_job_split)
        else:
            self.job_scroll.setMinimumHeight(0)
            self._job_split_ready = False
            self._apply_job_split()
        width = max(160, self.job_host.width() or self.width() - 48)
        for index, (row_widget, label, bar) in enumerate(self.job_bars):
            if index >= len(rows):
                row_widget.setVisible(False)
                continue
            item = rows[index]
            text = lane_bar_text(item.get('name'), item.get('percent'), item.get('pass_name'))
            shown = label.fontMetrics().elidedText(text, Qt.ElideMiddle, width)
            if label.text() != shown:
                label.setText(shown)
            label.setToolTip(text)
            percent = max(0, min(100, int(round(float(item.get('percent') or 0)))))
            if bar.value() != percent:
                bar.setValue(percent)
            row_widget.setVisible(True)

    def set_eta(self, text):
        text = str(text or '')
        show = bool(text.strip())
        self.eta.setText(text)
        self.eta.setVisible(show)
        if show:
            self.eta.setToolTip(text)

    def set_batch_count(self, started, total):
        text = batch_count_text(started, total)
        if self.work != 'encode' or not text:
            self.batch_count.setText('')
            self.batch_count.setVisible(False)
            return
        shown = text.split('/')
        self.batch_count.setText(text)
        self.batch_count.setToolTip(f'{shown[0]} of {shown[1]} files in this batch have started.')
        self.batch_count.setVisible(True)

    def convert_finished(self, payload):
        if self.work != 'encode':
            return
        keep_going = self.continuous_run and not payload.get('cancelled') and not payload.get('stopped_after')
        if not keep_going:
            self.continuous_run = False
            self.continuous_resume = None
            self._stop_wait_clock()
            self.work = 'idle'
            self.awake.stop()
        self.set_lanes([])
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self.set_eta('')
        self.set_batch_count(0, 0)
        self.skips = payload['skips']
        write_skips(self.skips)
        self.saved_bytes = payload['saved']
        self._sync_pending()
        self.refill()
        if payload.get('stopped_after') and not payload.get('cancelled'):
            self.status.setText('Stopped after the current file')
            self.log('Stopped after the current file. The computer stays on.', 'text')
        elif payload['cancelled']:
            self.status.setText('Convert stopped')
            self.log('Convert stopped. The computer stays on.', 'text')
        else:
            text = payload.get('summary') or f"Complete. Saved about {format_byte_size(self.saved_bytes)}."
            self.status.setText(text)
            self.log(text, 'ok')
        opened_steps = self.show_recycle_problems(payload['book'])
        if keep_going:
            if opened_steps:
                self._end_continuous()
                self.log('The manual steps are open, so Continuous stopped. The computer stays on.', 'text')
                return
            if self.continuous_resume:
                self.log('Looking for the next files.', 'text')
                self._continuous_scan()
            else:
                self._begin_continuous_wait()
            return
        if not payload.get('cancelled') and not payload.get('stopped_after'):
            if self.shutdown.isChecked() and opened_steps:
                self.log('The manual steps are open, so the computer stays on.', 'text')
            elif self.shutdown.isChecked():
                self.offer_shutdown()
        self._refresh()

    def _drain_scan_events(self):
        if self._scan_draining:
            return
        worker = self.worker
        if worker is None or not hasattr(worker, 'events'):
            self._scan_timer.stop()
            return
        self._scan_draining = True
        try:
            for _ in range(40):
                try:
                    kind, payload = worker.events.get_nowait()
                except queue.Empty:
                    return
                if kind == 'progress':
                    self.on_scan_progress(*payload)
                elif kind == 'hit':
                    self.add_hit(payload[0])
                elif kind == 'reading':
                    seen, name = payload
                    self.status.setText(f'Reading files... {seen}. {name}')
                elif kind == 'done':
                    self._scan_timer.stop()
                    if isinstance(worker, ForceWorker):
                        self.force_finished(payload[0])
                    else:
                        self.scan_finished(payload[0])
                    return
        finally:
            self._scan_draining = False

    def _drain_convert_events(self):
        worker = self.worker
        if worker is None:
            self._convert_timer.stop()
            return
        for _ in range(200):
            try:
                kind, payload = worker.events.get_nowait()
            except queue.Empty:
                return
            if kind == 'activity':
                self.log(payload[0], payload[1])
            elif kind == 'progress':
                self._set_single_progress(payload[0])
            elif kind == 'lanes':
                self.set_lanes(payload[0])
            elif kind == 'fault':
                self._add_fault(payload[0])
            elif kind == 'file':
                self.on_file_update(payload[0])
            elif kind == 'eta':
                self.set_eta(payload[0])
            elif kind == 'batch':
                self.set_batch_count(payload[0], payload[1])
            elif kind == 'done':
                self._convert_timer.stop()
                self.convert_finished(payload[0])
                return
        # The batch thread can die without posting done. The window used to
        # stay on Converting. Finish from the rows it still holds.
        if self.work == 'encode' and not worker.is_alive() and worker.events.empty():
            self._convert_timer.stop()
            self.convert_finished({
                'book': worker.book,
                'skips': list(worker.skips),
                'saved': worker.saved,
                'cancelled': bool(worker.cancel.is_set()),
                'stopped_after': bool(worker._stopped) and not worker.cancel.is_set(),
                'summary': finish_summary(worker.rows, worker.saved),
            })

    def on_file_update(self, row):
        apply_encode_snapshot(self.rows, row)
        if row.get('status') == 'Ready to delete' and row.get('pending_id'):
            self._sync_pending()
        self.refill()

    def request_cancel(self):
        if self.work == 'idle':
            return
        if self.work == 'wait':
            self._end_continuous()
            self.status.setText('Continuous stopped')
            self.log('Continuous stopped. The computer stays on.', 'text')
            return
        self.continuous_run = False
        self._stop_wait_clock()
        self.cancel.set()
        self.status.setText('Stopping...')

    def request_stop_after(self):
        worker = self.worker
        if self.work != 'encode' or worker is None:
            return
        worker.stop_after.set()
        self.status.setText('Stopping after the current file')
        self.log('Stopping after the files already encoding.', 'text')

    def request_continue(self):
        worker = self.worker
        if self.work != 'encode' or worker is None:
            return
        worker.stop_after.clear()
        worker._resume.set()
        self.status.setText('Converting...')
        self.log('Continuing the rest of this batch.', 'text')

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.request_cancel()
            return
        super().keyPressEvent(event)

    def selected_row(self):
        indexes = self.table.selectionModel().selectedRows()
        if not indexes:
            return None
        shown = self.shown_rows()
        index = indexes[0].row()
        if 0 <= index < len(shown):
            return shown[index]
        return None

    def start_force(self):
        if self.work != 'idle':
            return
        if missing_tools():
            QMessageBox.warning(self, 'Video Dehydrator', 'FFmpeg and HandBrake need to be in the tools folder.')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Manual')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Convert a file or folder even when it is under the budget.'))
        path = QLineEdit()
        selected = self.selected_row()
        if selected:
            path.setText(selected.get('source') or selected.get('path') or '')
        else:
            path.setText(self.folder.text().strip())
        file_button = QPushButton('Browse file')
        folder_button = QPushButton('Browse folder')
        subs = QCheckBox('Include subfolders')
        subs.setChecked(self.subfolders.isChecked())
        subs.setToolTip('Also convert videos in folders inside this folder.')
        test = QPushButton('Test savings')
        now = QPushButton('Convert now')
        cancel = QPushButton('Cancel')
        test.setToolTip('Read the files and show the estimated savings. Nothing is encoded yet.')
        now.setToolTip('Convert without the savings estimate.')
        cancel.setToolTip('Leave the files alone.')
        choice = {'mode': ''}
        def pick_file():
            name, _filter = QFileDialog.getOpenFileName(dialog, 'Select a video', path.text())
            if name:
                path.setText(name)
        def pick_folder():
            name = QFileDialog.getExistingDirectory(dialog, 'Select folder', path.text())
            if name:
                path.setText(name)
        def go(mode):
            if not path.text().strip() or not os.path.exists(path.text().strip()):
                return
            choice['mode'] = mode
            choice['path'] = path.text().strip()
            choice['recurse'] = subs.isChecked()
            dialog.accept()
        file_button.clicked.connect(pick_file)
        folder_button.clicked.connect(pick_folder)
        test.clicked.connect(lambda: go('test'))
        now.clicked.connect(lambda: go('now'))
        cancel.clicked.connect(dialog.reject)
        row = QHBoxLayout()
        row.addWidget(path, 1)
        row.addWidget(file_button)
        layout.addLayout(row)
        layout.addWidget(folder_button)
        layout.addWidget(subs)
        buttons = QHBoxLayout()
        buttons.addWidget(test)
        buttons.addWidget(now)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        dialog.exec()
        if not choice.get('mode'):
            return
        self._force_choice = choice
        self.cancel.clear()
        self.work = 'scan'
        self.awake.start()
        self.status.setText('Reading files...')
        self.worker = ForceWorker(
            choice['path'], choice['recurse'] and os.path.isdir(choice['path']),
            choice['mode'] == 'test', str(self.tools['ffprobe']), self.cancel,
        )
        self._scan_timer.start()
        self.worker.start()
        self._refresh()

    def force_finished(self, payload):
        self.work = 'idle'
        self.awake.stop()
        self._refresh()
        if payload.get('cancelled'):
            self.status.setText('Scan stopped')
            return
        files = payload.get('files') or []
        if self._force_choice.get('mode') == 'test':
            report = format_force_report(files)
            ready = [item for item in files if item.get('can_convert')]
            dialog = QDialog(self)
            dialog.setWindowTitle('Test savings')
            layout = QVBoxLayout(dialog)
            text = QPlainTextEdit()
            text.setReadOnly(True)
            text.setPlainText(report)
            proceed = QPushButton('Proceed')
            cancel = QPushButton('Cancel')
            proceed.setToolTip('Convert these files.')
            cancel.setToolTip('Do not convert.')
            proceed.setEnabled(bool(ready))
            go = {'ok': False}
            def accept():
                go['ok'] = True
                dialog.accept()
            proceed.clicked.connect(accept)
            cancel.clicked.connect(dialog.reject)
            layout.addWidget(text)
            buttons = QHBoxLayout()
            buttons.addStretch(1)
            buttons.addWidget(proceed)
            buttons.addWidget(cancel)
            layout.addLayout(buttons)
            dialog.resize(640, 420)
            dialog.exec()
            if not go['ok']:
                return
            files = ready
        self._begin_force(files)

    def _begin_force(self, files):
        rows = []
        for item in files:
            if not item.get('can_convert'):
                continue
            rows.append({
                'path': item['path'],
                'name': item.get('name') or os.path.basename(item['path']),
                'checked': True,
                'status': 'Forced',
                'width': item.get('width') or 0,
                'height': item.get('height') or 0,
                'duration': item.get('duration') or 0,
                'size': item.get('size') or 0,
                'old_bytes': None,
                'gibph': item.get('gibph'),
                'budget': item.get('budget'),
                'over': item.get('over'),
                'target': item.get('target') or 0,
                'estimate': item.get('estimate'),
                'estimate_rough': bool(item.get('estimate_rough')),
                'video_bitrate': item.get('video_bitrate') or 0,
                'codec': item.get('codec') or '',
                'audio': [],
                'subs': 0,
                'reason': item.get('reason') or '',
                'anchor': item.get('anchor') or '',
                'ten_bit': bool(item.get('ten_bit')),
                'kept': '',
                'new': '',
                'source': item['path'],
                'pending_id': '',
                'batch': '',
                'probe': item.get('probe'),
            })
        if not rows:
            QMessageBox.information(self, 'Video Dehydrator', 'No video can be converted.')
            return
        if not self.auto_ask():
            return
        keep = [row for row in self.rows if row.get('pending_id')]
        self.rows = keep + rows
        self.log('The scanned list was replaced. Files still waiting in .vd-originals stay.', 'text')
        self.refill()
        self._start_convert(rows, force=True)

    def compare(self):
        row = self.selected_row()
        if not row or row['status'] != 'Ready to delete' or not row.get('kept') or not row.get('new'):
            QMessageBox.information(self, 'Video Dehydrator', 'Select a file marked Ready to delete.')
            return
        dialog = CompareDialog(self, str(self.tools['ffmpeg']), str(self.tools['ffplay']), row['kept'], row['new'], row.get('duration') or 0)
        dialog.exec()

    def undo(self):
        ready = [row for row in self.pending if row.get('kept') and os.path.isfile(str(row.get('kept')))]
        if not ready:
            return
        batch = str(ready[-1].get('batch') or '')
        group = [row for row in ready if str(row.get('batch') or '') == batch] if batch else [ready[-1]]
        names = '\n'.join(os.path.basename(str(row.get('source') or row.get('new') or '')) for row in group[:8])
        answer = QMessageBox.question(self, 'Video Dehydrator', f"Undo the last conversion?\n\n{len(group)} file(s) will be put back, and the new files will be deleted.\n\n{names}")
        if answer != QMessageBox.Yes:
            return
        book = RecycleBook()
        for row in group:
            try:
                undo_replaced_file(str(row['source']), str(row['kept']), str(row['new']), book)
                self.pending = [item for item in self.pending if item.get('id') != row.get('id')]
                self.rows = [item for item in self.rows if item.get('pending_id') != row.get('id')]
                self.log(f"Restored {os.path.basename(str(row.get('source')))}.", 'ok')
            except Exception as exc:
                self.log(f"Could not undo {os.path.basename(str(row.get('source') or ''))}. {exc}", 'err')
        write_pending(self.pending)
        self.refill()
        self.show_recycle_problems(book)

    def delete_confirm_hidden(self) -> bool:
        saved = str(self.settings.get('deleteConfirmVersion') or '')
        if not saved.strip():
            return False
        return compare_versions(saved, app_version()) == 0

    def _on_selection(self):
        if self.loading:
            return
        self._refresh()

    def delete_originals(self):
        if self.work != 'idle':
            return
        chosen = delete_targets(self.rows, self.selected_row())
        if not chosen:
            QMessageBox.information(self, 'Video Dehydrator', 'Select a file marked Ready to delete.')
            return
        if not self.delete_confirm_hidden():
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle('Video Dehydrator')
            word = 'original' if len(chosen) == 1 else 'originals'
            names = '\n'.join(row.get('name') or os.path.basename(str(row.get('kept') or '')) for row in chosen[:8])
            box.setText(
                f"Delete {len(chosen)} {word}?\n\nThe new smaller files stay where the originals were. "
                "The #recycle copy is removed only when Clear the drive recycle copy is on. "
                "The .plexignore from that convert is removed when it only hides the holding folder.\n\n"
                + names
            )
            box.setStandardButtons(QMessageBox.Yes | QMessageBox.Cancel)
            box.button(QMessageBox.Yes).setText('Delete')
            box.button(QMessageBox.Cancel).setText('Cancel')
            box.setDefaultButton(QMessageBox.Cancel)
            hide = QCheckBox("Don't show this in the future")
            hide.setToolTip('This question comes back when a new version of the program is installed.')
            box.setCheckBox(hide)
            box.setWindowModality(Qt.ApplicationModal)
            box.setWindowFlag(Qt.WindowStaysOnTopHint, True)
            self.status.setText('Answer the question to delete the original.')
            box.show()
            box.raise_()
            box.activateWindow()
            answer = box.exec()
            if answer != QMessageBox.Yes:
                self.status.setText('The original was kept.')
                return
            if hide.isChecked():
                self.settings['deleteConfirmVersion'] = app_version()
                self.persist()
        book = RecycleBook()
        removed = 0
        for row in chosen:
            try:
                remove_kept_original(row['kept'], row.get('new') or '', book)
                self.pending = [item for item in self.pending if item.get('id') != row.get('pending_id')]
                row['status'] = 'Original deleted'
                row['kept'] = ''
                row['pending_id'] = ''
                row['checked'] = False
                removed += 1
                self.log(f"Deleted original of {row['name']}.", 'ok')
            except Exception as exc:
                self.log(f"Could not delete {os.path.basename(row.get('kept') or '')}. {exc}", 'err')
        write_pending(self.pending)
        self.refill()
        self.status.setText(f'Deleted {removed} originals.')
        self.show_recycle_problems(book)

    def show_recycle_problems(self, book: RecycleBook) -> bool:
        problems = book.problems()
        if not problems:
            return False
        for row in problems:
            row['shown'] = True
            self.log(row.get('message') or '', 'err')
        if self.settings.get('recycleAlertMuted'):
            return False
        dialog = QDialog(self)
        dialog.setWindowTitle('Video Dehydrator')
        dialog.resize(560, 420)
        layout = QVBoxLayout(dialog)
        intro = QLabel(
            "The original is already deleted from the library. The drive recycle bin may still have a copy, and the program could not remove it.\n\n"
            "The button below opens the manual steps. Those steps remove only .vd-originals folders inside #recycle."
        )
        intro.setWordWrap(True)
        detail = QPlainTextEdit()
        detail.setReadOnly(True)
        detail.setPlainText('\n\n'.join((row.get('name') or '') + '\n' + (row.get('message') or '') + '\n' + (row.get('recycle_file') or '') for row in problems[:8]))
        steps = QPushButton('Show the manual deletion steps')
        mute = QPushButton('Mute')
        close = QPushButton('Close')
        mute.setToolTip('Hide this window after this one time.')
        close.setToolTip('Close this list. It opens again next time.')
        opened = {'steps': False}
        def open_steps():
            opened['steps'] = True
            dialog.accept()
            self.show_help('Drive recycle bin')
        def do_mute():
            self.settings['recycleAlertMuted'] = True
            self.persist()
            dialog.reject()
        steps.clicked.connect(open_steps)
        mute.clicked.connect(do_mute)
        close.clicked.connect(dialog.reject)
        layout.addWidget(intro)
        layout.addWidget(detail, 1)
        layout.addWidget(steps)
        layout.addWidget(mute)
        layout.addWidget(close)
        dialog.exec()
        return opened['steps']

    def show_help(self, section):
        dialog = QDialog(self)
        dialog.setWindowTitle('How this works')
        dialog.resize(760, 640)
        layout = QHBoxLayout(dialog)
        names = QComboBox()
        browser = QTextBrowser()
        blocks = []
        for title, body in helptext.SECTIONS:
            names.addItem(title)
            anchor = _help_anchor(title)
            text = html.escape(body).replace('\n', '<br>')
            blocks.append(f'<a name="{anchor}"></a><h2>{html.escape(title)}</h2><p>{text}</p>')
        browser.setHtml(''.join(blocks))
        def jump():
            browser.scrollToAnchor(_help_anchor(names.currentText()))
        names.currentIndexChanged.connect(lambda _index: jump())
        if section:
            index = names.findText(section)
            if index >= 0:
                names.setCurrentIndex(index)
        QTimer.singleShot(0, jump)
        side = QVBoxLayout()
        side.addWidget(names)
        side.addStretch(1)
        layout.addLayout(side)
        layout.addWidget(browser, 1)
        dialog.exec()

    def offer_shutdown(self):
        try:
            subprocess.run(['shutdown', '-h', '+1', 'Video Dehydrator finished converting.'], check=False)
        except OSError:
            self.log('The computer will stay on. Shutdown could not be scheduled.', 'err')
            return
        dialog = QDialog(self)
        dialog.setWindowTitle('Video Dehydrator')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('The computer will shut down in about one minute.'))
        buttons = QHBoxLayout()
        cancel = QPushButton('Cancel')
        now = QPushButton('Shut down now')
        buttons.addWidget(cancel)
        buttons.addWidget(now)
        layout.addLayout(buttons)
        choice = {'now': False, 'cancel': False}
        def do_cancel():
            choice['cancel'] = True
            dialog.accept()
        def do_now():
            choice['now'] = True
            dialog.accept()
        cancel.clicked.connect(do_cancel)
        now.clicked.connect(do_now)
        dialog.exec()
        if choice['cancel'] or not choice['now']:
            subprocess.run(['shutdown', '-c'], check=False)
            self.log('Shutdown cancelled. The computer stays on.', 'text')
            return
        subprocess.run(['shutdown', '-h', '+0', 'Video Dehydrator finished converting.'], check=False)

    def clear_skips(self):
        count = len(self.skips)
        if count < 1:
            return
        answer = QMessageBox.question(self, 'Video Dehydrator', f'Forget {count} file(s) that were skipped because the new copy was larger?\n\nThe next scan can list them again.')
        if answer != QMessageBox.Yes:
            return
        self.skips = []
        write_skips(self.skips)
        self.log(f'Forgot {count} skipped files. Scan again to list them.', 'text')

    def clear_issues(self):
        count = len(self._issue_paths())
        if count < 1:
            return
        word = 'file' if count == 1 else 'files'
        answer = QMessageBox.question(
            self,
            'Video Dehydrator',
            f'Forget {count} failed {word} so the next scan can list them?\n\nThe failure log stays in app/failure-log.json.',
        )
        if answer != QMessageBox.Yes:
            return
        self._clear_issue_marks()

    def _clear_issue_marks(self):
        count = len(self._issue_paths())
        self.faults = []
        write_faults(self.faults)
        self._refresh_fault_button()
        self._refresh()
        if count:
            word = 'file' if count == 1 else 'files'
            self.log(f'Cleared {count} issue {word}. The next scan can list them. The failure log stays in app/failure-log.json.', 'text')

    def _refresh_fault_button(self):
        count = len(self.faults or [])
        self.fault_button.setEnabled(count > 0)
        if count > 1:
            self.fault_button.setText(f'Faulty source file ({count})')
        else:
            self.fault_button.setText('Faulty source file')
        if count == 1:
            self.fault_button.setToolTip('1 file failed. Click to open a GitHub report with the file and the log.')
        elif count > 1:
            self.fault_button.setToolTip(f'{count} files failed. Click to open a GitHub report with the files and the logs.')
        else:
            self.fault_button.setToolTip('Turns red when a file fails the encode or the end check.')

    def _add_fault(self, record):
        if not isinstance(record, dict) or not record.get('source'):
            return
        self.faults = merge_fault(self.faults, record)
        write_faults(self.faults)
        append_failure_log(record)
        self._refresh_fault_button()
        name = record.get('name') or 'file'
        self.log(f'Faulty source file: {name}. It stays off later scans until Clear issues.', 'err')
        if not self._failure_log_noted:
            self._failure_log_noted = True
            self.log(f'The failure log is {failure_log_path()}.', 'text')

    def show_faults(self):
        records = [row for row in (self.faults or []) if isinstance(row, dict) and row.get('source')]
        if not records:
            self._refresh_fault_button()
            return
        full = format_fault_report(records, app_version(), os_label())
        issue = fault_issue_request(records, app_version(), os_label())
        dialog = QDialog(self)
        dialog.setWindowTitle('Faulty source file')
        dialog.resize(640, 420)
        layout = QVBoxLayout(dialog)
        count = len(records)
        word = 'file' if count == 1 else 'files'
        layout.addWidget(QLabel(
            f'{count} {word} failed the encode or the end check. The original stayed in place.\n\n'
            'Open GitHub report fills in a new issue with the path, the probe, the failure, the encode command, and the HandBrake notes. '
            'You submit it on the GitHub page. This program does not send it. The same report is copied, in case the page cuts it off. '
            'These files stay off later scans until you click Clear issues. The failure log stays in app/failure-log.json.'
        ))
        listing = QPlainTextEdit()
        listing.setReadOnly(True)
        lines = []
        for record in records:
            reason = str(record.get('reason') or '')
            if len(reason) > 180:
                reason = reason[:180] + '...'
            lines.append(f"{record.get('name') or 'file'}\n{reason}")
        listing.setPlainText('\n\n'.join(lines))
        layout.addWidget(listing, 1)
        if issue.get('trimmed'):
            layout.addWidget(QLabel('The HandBrake notes in the link are shortened. The copy has the full notes.'))
        buttons = QHBoxLayout()
        open_button = QPushButton('Open GitHub report')
        cancel = QPushButton('Not now')
        buttons.addStretch(1)
        buttons.addWidget(open_button)
        buttons.addWidget(cancel)
        layout.addLayout(buttons)
        go = {'open': False}
        def accept():
            go['open'] = True
            dialog.accept()
        open_button.clicked.connect(accept)
        cancel.clicked.connect(dialog.reject)
        dialog.exec()
        if not go['open']:
            return
        QApplication.clipboard().setText(full)
        self.open_url(issue['url'])
        answer = QMessageBox.question(
            self,
            'Faulty source file',
            'The GitHub page is open and the report is on the clipboard.\n\nTurn the alert off after you submit the issue? Those files can be scanned again. The failure log stays.',
        )
        if answer != QMessageBox.Yes:
            return
        self._clear_issue_marks()
        self.log('Fault report opened. The alert is off.', 'text')

    def report_bug(self):
        dialog = QDialog(self)
        dialog.setWindowTitle('Video Dehydrator')
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel('Report a bug opens a GitHub page. This version and the system name are filled in. Nothing else is added unless you check the box.\n\nThis program does not send the report.'))
        include = QCheckBox('Include latest activity')
        include.setEnabled(bool(self.activity.toPlainText().strip()))
        buttons = QHBoxLayout()
        open_button = QPushButton('Open report')
        cancel = QPushButton('Cancel')
        buttons.addStretch(1)
        buttons.addWidget(open_button)
        buttons.addWidget(cancel)
        layout.addWidget(include)
        layout.addLayout(buttons)
        go = {'open': False}
        def accept():
            go['open'] = True
            dialog.accept()
        open_button.clicked.connect(accept)
        cancel.clicked.connect(dialog.reject)
        dialog.exec()
        if not go['open']:
            return
        activity = ''
        if include.isChecked():
            lines = [line for line in self.activity.toPlainText().splitlines() if line.strip()]
            activity = '\n'.join(lines[-40:])
            while activity and len(quote(activity)) > 4500:
                activity = '\n'.join(activity.splitlines()[1:])
        url = ISSUE_URL + '&version=' + quote(app_version()) + '&windows=' + quote(os_label())
        if activity:
            url += '&activity=' + quote(activity)
        self.open_url(url)

    def open_url(self, url):
        allowed = url == KOFI or url.startswith(ISSUE_URL) or url.startswith(FAULT_ISSUE_URL)
        if not allowed:
            return
        webbrowser.open(url)

    def check_for_updates(self):
        worker = getattr(self, 'update_worker', None)
        if worker is not None and worker.isRunning():
            return
        self.status.setText('Checking for updates...')

        class UpdateWorker(QThread):
            found = Signal(object)
            def run(self_inner):
                try:
                    request = Request(LINUX_RELEASES, headers={'User-Agent': 'VideoDehydrator', 'Accept': 'application/vnd.github+json'})
                    with urlopen(request, timeout=20) as response:
                        import json
                        payload = json.loads(response.read().decode('utf-8'))
                except Exception as exc:
                    self_inner.found.emit({'error': str(exc)})
                    return
                tag = str(payload.get('tag_name') or '')
                self_inner.found.emit({'tag': tag, 'asset': linux_release_asset(payload)})

        self.update_worker = UpdateWorker()
        self.update_worker.found.connect(self.update_found)
        self.update_worker.start()

    def update_found(self, payload):
        if payload.get('error'):
            self.status.setText('Could not check for updates.')
            self.log('Could not check for updates. ' + payload['error'], 'err')
            return
        tag = str(payload.get('tag') or '')
        asset = payload.get('asset')
        if not linux_release_is_update(tag, app_version(), asset):
            self.update_offer = None
            self.status.setText('This is the newest published Linux version.')
            self.update_button.setEnabled(False)
            return
        remote = tag[1:] if tag[:1].lower() == 'v' else tag
        self.update_offer = {'tag': remote, 'asset': asset}
        self.status.setText(f'Version {remote} is available.')
        self.update_button.setEnabled(bool(asset and asset.get('url')))
        if asset:
            self.update_button.setToolTip(f"Download {asset.get('name')} and run its installer.")
        else:
            self.update_button.setToolTip('The published file is the Windows installer. This Linux copy does not download it.')
            self.log(f'Version {remote} is published for Windows. This Linux copy does not download that installer.', 'text')
        saved = str(self.settings.get('updatePrompt') or '')
        if compare_versions(saved, remote) == 0:
            return
        self.show_update_ready(remote, bool(asset))

    def show_update_ready(self, remote, has_linux):
        text = f'Version {remote} is available.'
        if not has_linux:
            text += '\n\nThe published file is the Windows installer. This Linux copy does not download it.'
        QMessageBox.information(self, 'Video Dehydrator', text)
        self.settings['updatePrompt'] = remote
        self.persist()

    def install_update(self):
        offer = self.update_offer or {}
        asset = offer.get('asset') or {}
        name = str(asset.get('name') or '')
        url = str(asset.get('url') or '')
        size = int(asset.get('size') or 0)
        lowered = name.lower()
        if 'linux' not in lowered or not lowered.endswith(('.tar.gz', '.tar.xz', '.run')):
            return
        if not url.startswith(LINUX_DOWNLOAD_PREFIX):
            return
        if size > 500 * 1024 * 1024:
            QMessageBox.warning(self, 'Video Dehydrator', 'That published file is too large to install from here.')
            return
        answer = QMessageBox.question(
            self, 'Video Dehydrator',
            f'Download {name} and run its installer?\n\nThe program closes after the download checks out.',
        )
        if answer != QMessageBox.Yes:
            return
        self.update_button.setEnabled(False)
        self.status.setText('Downloading the update...')

        class DownloadWorker(QThread):
            done = Signal(object)
            def run(self_inner):
                try:
                    request = Request(url, headers={'User-Agent': 'VideoDehydrator', 'Accept': 'application/octet-stream'})
                    with urlopen(request, timeout=300) as response:
                        data = response.read(500 * 1024 * 1024 + 1)
                    if len(data) > 500 * 1024 * 1024:
                        self_inner.done.emit({'error': 'The download is larger than this installer accepts.'})
                        return
                    if size and len(data) != size:
                        self_inner.done.emit({'error': f'The download is {len(data)} bytes. The published file is {size} bytes.'})
                        return
                    folder = Path(tempfile.mkdtemp(prefix='video-dehydrator-'))
                    archive = folder / name
                    archive.write_bytes(data)
                    if lowered.endswith('.run'):
                        archive.chmod(0o755)
                        self_inner.done.emit({'script': str(archive)})
                        return
                    unpack = folder / 'unpack'
                    unpack.mkdir()
                    with tarfile.open(archive) as tar:
                        _safe_extract(tar, unpack)
                    scripts = [
                        path for path in unpack.rglob('install.sh')
                        if path.is_file() and '__MACOSX' not in path.parts
                    ]
                    if len(scripts) != 1:
                        self_inner.done.emit({'error': 'The archive does not contain one install.sh.', 'folder': str(unpack)})
                        return
                    scripts[0].chmod(0o755)
                    self_inner.done.emit({'script': str(scripts[0])})
                except Exception as exc:
                    self_inner.done.emit({'error': str(exc)})

        self.download_worker = DownloadWorker()
        self.download_worker.done.connect(self.update_downloaded)
        self.download_worker.start()

    def update_downloaded(self, payload):
        if payload.get('error'):
            self.update_button.setEnabled(True)
            self.status.setText('The update was not installed.')
            self.log('The update was not installed. ' + payload['error'], 'err')
            return
        script = payload.get('script')
        if not script:
            return
        log_dir = Path.home() / '.local' / 'state' / 'video-dehydrator'
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = open(log_dir / 'install.log', 'ab', buffering=0)
        subprocess.Popen(
            ['bash', script],
            cwd=str(Path(script).parent),
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
        QApplication.quit()

    def apply_folder(self):
        name = self.folder_pick.currentText()
        if name == 'All folders':
            return
        for row in self.rows:
            parent = os.path.dirname(row.get('source') or row['path'])
            row['checked'] = parent == name and row['status'] in FOLDER_STATUSES
        self.refill()

    def apply_over(self):
        label = self.over_pick.currentText().lower()
        if label == 'all overages':
            return
        for row in self.rows:
            band = over_band_id(row.get('over')) if row.get('status') in ('Bloated', 'Failed') else ''
            row['checked'] = band == label
        self.refill()

    def reprice_rows(self):
        from .engine import Probe
        kept = []
        removed = 0
        for row in self.rows:
            if row['status'] not in ('Bloated', 'Can shrink', 'Failed', 'Skipped'):
                kept.append(row)
                continue
            probe = row.get('probe')
            if probe is None and row.get('width') and row.get('height'):
                codec = str(row.get('codec') or '')
                probe = Probe(
                    width=int(row['width']),
                    height=int(row['height']),
                    size_bytes=int(row.get('size') or 0),
                    duration_sec=float(row.get('duration') or 0),
                    video_bitrate=int(row.get('video_bitrate') or 0),
                    video_codec=codec,
                    already_efficient=codec.lower() in ('hevc', 'h265', 'av1'),
                )
            if probe is None:
                kept.append(row)
                continue
            decision = bloat_decision(probe)
            if decision['decision'] in ('lean', 'within', 'dv'):
                removed += 1
                continue
            if decision['decision'] not in ('bloated', 'shrink'):
                kept.append(row)
                continue
            row['budget'] = decision['budget_gibph']
            row['target'] = decision['target_kbps']
            row['gibph'] = decision['gibph']
            row['over'] = over_ratio(decision['gibph'], decision['budget_gibph'])
            row['estimate'] = decision['estimate_bytes']
            row['estimate_rough'] = decision['estimate_rough']
            if row['status'] in ('Bloated', 'Can shrink'):
                row['status'] = 'Can shrink' if decision['decision'] == 'shrink' else 'Bloated'
                row['reason'] = decision['reason']
                row['checked'] = True
            kept.append(row)
        self.rows = kept
        self.apply_show_filter()
        return removed

    def sort_column(self, index):
        if getattr(self, '_skip_sort', False):
            self._skip_sort = False
            return
        def key(row):
            if index == 0:
                return (row.get('name') or '').casefold()
            if index == 6:
                return row.get('over') if row.get('over') is not None else -1
            if index == 10:
                saved = space_saved_bytes(row.get('size'), row.get('old_bytes'))
                return saved if saved is not None else -1
            if index == 11:
                guess = estimated_savings_bytes(row.get('size'), row.get('estimate'), row.get('old_bytes'))
                return guess if guess is not None else -1
            if index == 4:
                return row.get('gibph') if row.get('gibph') is not None else -1
            if index == 3:
                return row.get('size') or 0
            if index == 8:
                return row.get('estimate') or -1
            if index == 9:
                return row.get('status') or ''
            return (row.get('name') or '').casefold()
        descending = False
        if index in self._sort_desc:
            descending = self._sort_desc[index]
            self._sort_desc[index] = not descending
        self.rows.sort(key=key, reverse=descending)
        self.refill()

    def on_item_changed(self, item):
        if self.loading or item.column() != 0:
            return
        shown = self.shown_rows()
        index = item.row()
        if 0 <= index < len(shown):
            shown[index]['checked'] = item.checkState() == Qt.Checked
            self.update_savings()
            self._refresh()

    def add_table_row(self, row):
        index = self.table.rowCount()
        self.table.insertRow(index)
        name = QTableWidgetItem(row['name'])
        name.setFlags(name.flags() | Qt.ItemIsUserCheckable)
        name.setCheckState(Qt.Checked if row['checked'] else Qt.Unchecked)
        values = [
            name,
            QTableWidgetItem(f"{row['width']}x{row['height']}" if row.get('width') else ''),
            QTableWidgetItem(format_clock(row.get('duration') or 0) if row.get('duration') else ''),
            QTableWidgetItem(self.size_text(row)),
            QTableWidgetItem(format_rate(row.get('gibph'))),
            QTableWidgetItem(format_rate(row.get('budget'))),
            QTableWidgetItem(format_over_ratio(row.get('over'))),
            QTableWidgetItem('' if not row.get('target') else f"{row['target']} kbps"),
            QTableWidgetItem(self.new_size_text(row)),
            QTableWidgetItem(row['status']),
            QTableWidgetItem(self.saved_text(row)),
            QTableWidgetItem(self.guess_text(row)),
        ]
        for column, cell in enumerate(values):
            self.table.setItem(index, column, cell)
        anchor = next((item for item in BUDGET_ANCHORS if item['id'] == row.get('anchor')), None)
        if anchor:
            self.table.item(index, 1).setForeground(QColor(anchor['color']))
        band = over_band_id(row.get('over'))
        if band in OVER_COLORS and row['status'] in ('Bloated', 'Failed'):
            back, fore = OVER_COLORS[band]
            self.table.item(index, 6).setBackground(QColor(back))
            self.table.item(index, 6).setForeground(QColor(fore))

    def size_text(self, row) -> str:
        size = row.get('size') or 0
        old = row.get('old_bytes') or 0
        if old and size and old != size:
            return f"{format_byte_size(size)} from {format_byte_size(old)}"
        return format_byte_size(size) if size else ''

    def saved_text(self, row) -> str:
        saved = space_saved_bytes(row.get('size'), row.get('old_bytes'))
        if saved is None:
            return ''
        return format_byte_size(saved)

    def guess_text(self, row) -> str:
        guess = estimated_savings_bytes(row.get('size'), row.get('estimate'), row.get('old_bytes'))
        if guess is None:
            return ''
        text = format_byte_size(guess)
        if row.get('estimate_rough'):
            return '~' + text
        return text

    def new_size_text(self, row) -> str:
        if row['status'] in ('Ready to delete', 'Original deleted'):
            return ''
        estimate = row.get('estimate')
        if not estimate:
            return ''
        text = format_byte_size(int(estimate))
        if row.get('estimate_rough'):
            return '~' + text
        return text

    def refill(self):
        self.loading = True
        self.table.setRowCount(0)
        folders = []
        for row in self.shown_rows():
            self.add_table_row(row)
            parent = os.path.dirname(row.get('source') or row['path'])
            if row['status'] in FOLDER_STATUSES and parent not in folders:
                folders.append(parent)
        current = self.folder_pick.currentText()
        self.folder_pick.blockSignals(True)
        self.folder_pick.clear()
        self.folder_pick.addItem('All folders')
        for folder in folders:
            self.folder_pick.addItem(folder)
        index = self.folder_pick.findText(current)
        if index >= 0:
            self.folder_pick.setCurrentIndex(index)
        self.folder_pick.blockSignals(False)
        self.loading = False
        self.update_savings()
        self._refresh()

    def update_savings(self):
        total = 0
        any_row = False
        rough = False
        for row in self.rows:
            if row['checked'] and row['status'] in CONVERTIBLE and row.get('estimate') and row.get('size'):
                total += max(0, int(row['size']) - int(row['estimate']))
                any_row = True
                if row.get('estimate_rough'):
                    rough = True
        mark = '~' if rough else ''
        self.savings.setText('' if not any_row else f'Estimated savings {mark}{format_byte_size(total)}')

    def _load_pending_rows(self):
        for item in self.pending:
            if not item.get('kept') or not os.path.isfile(str(item.get('kept'))):
                continue
            self.rows.append({
                'path': item.get('new') or '',
                'name': os.path.basename(str(item.get('new') or item.get('source') or '')),
                'checked': False,
                'status': 'Ready to delete',
                'width': item.get('width') or 0,
                'height': item.get('height') or 0,
                'duration': item.get('duration') or 0,
                'size': item.get('new_bytes') or 0,
                'old_bytes': item.get('old_bytes') or 0,
                'gibph': None,
                'budget': None,
                'over': None,
                'target': item.get('target') or '',
                'estimate': None,
                'estimate_rough': False,
                'video_bitrate': 0,
                'codec': '',
                'audio': [],
                'subs': 0,
                'reason': 'Held original',
                'anchor': '',
                'ten_bit': False,
                'kept': item.get('kept') or '',
                'new': item.get('new') or '',
                'source': item.get('source') or '',
                'pending_id': item.get('id') or '',
                'batch': item.get('batch') or '',
                'probe': None,
            })
        self.refill()

    def _sync_pending(self):
        existing = {item.get('id'): item for item in self.pending if item.get('id')}
        for row in self.rows:
            if row['status'] == 'Ready to delete' and row.get('pending_id'):
                existing[row['pending_id']] = {
                    'id': row['pending_id'],
                    'source': row.get('source') or '',
                    'kept': row.get('kept') or '',
                    'new': row.get('new') or row.get('path') or '',
                    'batch': row.get('batch') or '',
                    'width': row.get('width') or 0,
                    'height': row.get('height') or 0,
                    'duration': row.get('duration') or 0,
                    'old_bytes': row.get('old_bytes') or 0,
                    'new_bytes': row.get('size') or 0,
                    'target': row.get('target') or 0,
                }
            elif row['status'] == 'Original deleted' and row.get('pending_id') in existing:
                existing.pop(row['pending_id'], None)
        self.pending = [item for item in existing.values() if item.get('kept') and os.path.isfile(str(item.get('kept')))]
        write_pending(self.pending)

    def _refresh(self):
        busy = self.work != 'idle'
        self.scan_button.setEnabled(not busy)
        encoding = self.work == 'encode'
        if self.continuous.isChecked():
            self.convert_button.setEnabled(not busy)
            self.convert_button.setToolTip('Scan the continuous folders, convert 50 files, then keep going.')
        else:
            self.convert_button.setEnabled((not busy) and any(row['checked'] and row['status'] in CONVERTIBLE for row in self.rows))
            self.convert_button.setToolTip('Shrink the checked bloated, can-shrink, failed, and skipped files.')
        self.cancel_button.setEnabled(busy)
        self.stop_after_button.setEnabled(encoding)
        self.continue_button.setEnabled(encoding)
        self.force_button.setEnabled((not busy) and not missing_tools())
        selected = self.selected_row()
        selected_ready = bool(selected and selected.get('status') == 'Ready to delete' and selected.get('kept'))
        checked_ready = any(row['checked'] and row['status'] == 'Ready to delete' and row.get('kept') for row in self.rows)
        self.delete_button.setEnabled((not busy) and (checked_ready or selected_ready))
        self.jobs_box.setEnabled((not busy) and not self.dynamic_jobs.isChecked())
        self.dynamic_jobs.setEnabled(not busy)
        self.cpu_use.setEnabled((not busy) and self.dynamic_jobs.isChecked())
        self.find_box.setEnabled((not busy) and not self.continuous.isChecked())
        self.continuous.setEnabled(not busy)
        self.interval_box.setEnabled(not busy)
        self.add_folder_button.setEnabled(not busy)
        self.remove_folder_button.setEnabled(not busy)
        self.folder_list.setEnabled(not busy)
        self.clear_issues_button.setEnabled(bool(self._issue_paths()))
        self.compare_button.setEnabled(not busy)
        self.undo_button.setEnabled((not busy) and any(os.path.isfile(str(item.get('kept') or '')) for item in self.pending))
        self.shutdown.setEnabled((not busy) and not self.continuous.isChecked())
        self.auto.setEnabled(not busy)
        self.recycle.setEnabled(not busy)

    def closeEvent(self, event):
        self.continuous_run = False
        self._stop_wait_clock()
        self.cancel.set()
        self.awake.stop()
        self.persist()
        super().closeEvent(event)


def _help_anchor(title: str) -> str:
    slug = ''.join(ch.lower() if ch.isalnum() else '-' for ch in title)
    while '--' in slug:
        slug = slug.replace('--', '-')
    return slug.strip('-')


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> None:
    root = dest.resolve()
    for member in tar.getmembers():
        name = member.name.replace('\\', '/')
        if name.startswith('/') or name.startswith('../') or '/../' in name or name == '..':
            raise RuntimeError('The archive has an unsafe path.')
        if member.issym() or member.islnk():
            raise RuntimeError('The archive contains a link. It was not unpacked.')
        target = (root / name).resolve()
        if target != root and root not in target.parents:
            raise RuntimeError('The archive has an unsafe path.')
    tar.extractall(root)


def main():
    app = QApplication([])
    app.setStyle('Fusion')
    app.setStyleSheet(indicator_style())
    folder = str(load_settings().get('folder') or '')
    recovery = recover_unfinished_encodes(folder)
    window = MainWindow()
    note = recovery_note(recovery['stopped'], len(recovery['removed']))
    if note:
        window.log(note, 'text')
    window.show()
    QThread.currentThread()
    app.aboutToQuit.connect(window.awake.stop)
    return app.exec()
