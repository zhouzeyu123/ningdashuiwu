"""Read-only six-channel gas detector integration for the inspection platform."""

import csv
import io
import json
import logging
import math
import os
import re
import sqlite3
import struct
import threading
import time
from contextlib import closing
from datetime import datetime, timezone
from typing import Literal

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

LOG = logging.getLogger(__name__)
CHANNELS = range(1, 7)
REGISTER_COUNT = 14
DATA_TIMEOUT = 4.0
SAMPLE_SAVE_PERIOD = 5.0
RETENTION_DAYS = 7
# Codes and layout come from the supplied YiYunTian V2.7 reader.
UNITS = (
    'ppm', '%VOL', '%LEL', 'pphm', 'mg/m³', 'ppb', 'mg/L', 'g/m³',
    '℃', 'RH', 'kPa', 'Nm³/h', 'µg/m³', '无量纲', 'µmol/mol', 'lx',
    'm', 'bar', 'ms', '°', 'mL/min', 'Pa', 'mm', 'dB', 'Hz', 'µSv',
)
GAS_NAMES = {
    'CO': '一氧化碳', 'H2S': '硫化氢', 'O2': '氧气', 'EX': '可燃气',
    'CO2': '二氧化碳', 'NOX': '氮氧化物', 'CH4': '甲烷', 'NH3': '氨气',
    'CL2': '氯气', 'SO2': '二氧化硫', 'NO2': '二氧化氮', 'H2': '氢气',
}
ALARM = {0: '正常', 1: '低报警', 2: '高报警', 3: '高低报警联动', 4: '离线', 5: '故障'}
ALARM_CODES = (1, 2, 3)


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec='milliseconds') if epoch is not None else None


def blank(channel, quality='unavailable'):
    return {'channel': channel, 'quality': quality, 'value': None, 'sample_at': None, 'alarm_code': None}


def decode_channel(channel, registers):
    if len(registers) != REGISTER_COUNT:
        raise ValueError('incorrect register count')
    data = struct.pack('>14H', *registers)
    raw, alarm_code, name, digits, unit_code, low, high = struct.unpack_from('>IH6sHHII', data)
    if digits > 3 or unit_code >= len(UNITS):
        raise ValueError('unrecognized scale or unit')
    gas = name.decode('ascii').strip('\0 ').upper()
    if not re.fullmatch(r'[A-Z0-9][A-Z0-9+._-]{0,5}', gas):
        raise ValueError('invalid gas name')
    quality = {4: 'offline', 5: 'fault'}.get(alarm_code, 'valid' if alarm_code in ALARM else 'unknown')
    scale = 10 ** digits
    return {
        'channel': channel, 'gas': gas, 'name': GAS_NAMES.get(gas, gas),
        'digits': digits, 'unit': UNITS[unit_code], 'low': low / scale, 'high': high / scale,
        'value': raw / scale if quality == 'valid' else None,
        'alarm_code': alarm_code, 'alarm': ALARM.get(alarm_code, f'未知状态 {alarm_code}'),
        'quality': quality, 'sample_at': time.time(),
    }


class GasConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    mode: Literal['disabled', 'live', 'demo'] = 'disabled'
    port: str = Field(default='', max_length=180)
    baud: Literal[1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200] = 9600
    address: int = Field(default=1, ge=1, le=247)

    @model_validator(mode='after')
    def validate_port(self):
        port_pattern = r'COM[1-9]\d*|/dev/tty(?:USB|ACM|AMA|S)[0-9]+|/dev/serial/by-id/[A-Za-z0-9_.:+-]+'
        if self.mode == 'live' and (not re.fullmatch(port_pattern, self.port) or self.port.endswith(('/.', '/..'))):
            raise ValueError('请选择检测仪的 Windows COM 或 Ubuntu 串口设备')
        return self


class GasHistory:
    def __init__(self, path):
        self.path = path
        self.initialized = False
        self.prune_after = 0

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def record(self, address, rows, periodic):
        with closing(self.connect()) as db, db:
            if not self.initialized:
                db.executescript("""
                    PRAGMA journal_mode=WAL;
                    CREATE TABLE IF NOT EXISTS samples (
                        id INTEGER PRIMARY KEY, ts REAL NOT NULL, address INTEGER NOT NULL,
                        channel INTEGER NOT NULL, gas TEXT NOT NULL, name TEXT NOT NULL, value REAL NOT NULL,
                        unit TEXT NOT NULL, alarm_code INTEGER NOT NULL, low REAL NOT NULL, high REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS gas_samples_time ON samples(ts);
                    CREATE INDEX IF NOT EXISTS gas_samples_channel ON samples(address, channel, ts);
                    CREATE TABLE IF NOT EXISTS alarms (
                        id INTEGER PRIMARY KEY, ts REAL NOT NULL, end_ts REAL, address INTEGER NOT NULL,
                        channel INTEGER NOT NULL, gas TEXT NOT NULL, name TEXT NOT NULL,
                        value REAL NOT NULL, unit TEXT NOT NULL, alarm_code INTEGER NOT NULL
                    );
                    CREATE UNIQUE INDEX IF NOT EXISTS open_gas_alarm ON alarms(address, channel) WHERE end_ts IS NULL;
                """)
                self.initialized = True
            now = time.time()
            if now >= self.prune_after:
                cutoff = now - RETENTION_DAYS * 86400
                db.execute('DELETE FROM samples WHERE ts < ?', (cutoff,))
                db.execute('DELETE FROM alarms WHERE end_ts < ?', (cutoff,))
                self.prune_after = now + 86400
            active = {row['channel']: row for row in db.execute(
                'SELECT id, channel, alarm_code, gas FROM alarms WHERE address=? AND end_ts IS NULL', (address,))}
            for row in rows:
                if row['quality'] != 'valid':
                    continue
                channel, code = row['channel'], row['alarm_code']
                current = active.get(channel)
                alerted = code in ALARM_CODES
                changed = bool(current) != alerted or bool(current and (current['alarm_code'], current['gas']) != (code, row['gas']))
                if changed and current:
                    db.execute('UPDATE alarms SET end_ts=? WHERE id=?', (row['sample_at'], current['id']))
                values = (row['sample_at'], address, channel, row['gas'], row['name'], row['value'], row['unit'], code)
                if changed and alerted:
                    db.execute('INSERT INTO alarms(ts,address,channel,gas,name,value,unit,alarm_code) VALUES(?,?,?,?,?,?,?,?)', values)
                if periodic or changed:
                    db.execute('INSERT INTO samples(ts,address,channel,gas,name,value,unit,alarm_code,low,high) VALUES(?,?,?,?,?,?,?,?,?,?)',
                               (*values, row['low'], row['high']))

    def unresolved(self, address):
        if not self.path.is_file():
            return []
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='alarms'").fetchone():
                return []
            return [dict(row) for row in db.execute(
                'SELECT channel, gas, name, alarm_code, ts FROM alarms WHERE address=? AND end_ts IS NULL ORDER BY channel',
                (address,))]

    def query(self, table, channel, since, until, limit):
        if not self.initialized:
            # A restarted service can still show history before sampling resumes.
            if not self.path.is_file():
                return []
        if table not in {'samples', 'alarms'}:
            raise ValueError('invalid history table')
        clauses, args = [], []
        for field, op, value in (('channel', '=', channel), ('ts', '>=', since), ('ts', '<=', until)):
            if value is not None:
                clauses.append(f'{field}{op}?')
                args.append(value)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with closing(self.connect()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                return []
            rows = db.execute(f'SELECT * FROM {table}{where} ORDER BY ts DESC,id DESC LIMIT ?', (*args, limit)).fetchall()
        return [{**dict(row), 'sample_at': utc(row['ts']), 'alarm': ALARM[row['alarm_code']],
                 **({'end_at': utc(row['end_ts'])} if table == 'alarms' else {})} for row in rows]


def open_instrument(config):
    import minimalmodbus
    instrument = minimalmodbus.Instrument(config.port, config.address, mode=minimalmodbus.MODE_RTU)
    try:
        instrument.serial.baudrate = config.baud
        instrument.serial.bytesize = 8
        instrument.serial.parity = 'N'
        instrument.serial.stopbits = 1
        instrument.serial.timeout = 0.35
        instrument.serial.write_timeout = 0.35
        return instrument
    except Exception:
        instrument.serial.close()
        raise


def demonstration():
    gases = ('CO', 'H2S', 'O2', 'EX', 'CO2', 'NOX')
    units = ('ppm', 'ppm', '%VOL', '%LEL', 'ppm', 'ppm')
    baseline = (2.0, 0.1, 20.8, 0.2, 480.0, 0.3)
    drift = (0.4, 0.03, 0.06, 0.07, 20, 0.07)
    now = time.time()
    return [{'channel': ch, 'gas': gas, 'name': GAS_NAMES[gas], 'unit': unit,
             'value': round(center + amplitude * math.sin(now / 7 + ch), 2), 'digits': 2,
             'quality': 'valid', 'alarm': '模拟读数', 'alarm_code': None, 'low': None, 'high': None, 'sample_at': now}
            for ch, gas, unit, center, amplitude in zip(CHANNELS, gases, units, baseline, drift)]


class GasMonitor:
    def __init__(self, root, opener=open_instrument):
        self.path = root / 'gas_monitor.local.json'
        self.history = GasHistory(root / 'logs/gas_monitor.sqlite3')
        self.opener = opener
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.halt = threading.Event()
        self.thread = None
        self.revision = 0
        self.config = GasConfig()
        self.rows = [blank(ch) for ch in CHANNELS]
        self.state = 'disabled'
        self.archive_error = False
        self.updated_at = None
        self.active_alarms = {}

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        if self.path.is_file():
            try:
                self.config = GasConfig.model_validate_json(self.path.read_text(encoding='utf-8-sig'))
            except (ValueError, OSError):
                self.state = 'config_error'
                LOG.warning('Invalid gas monitor configuration')
        self.halt.clear()
        self.thread = threading.Thread(target=self.run, name='gas-monitor', daemon=True)
        self.thread.start()

    def close(self):
        self.halt.set()
        self.wake.set()
        if self.thread:
            self.thread.join(timeout=5)

    def configure(self, config):
        with self.lock:
            temporary = self.path.with_suffix('.tmp')
            temporary.write_text(config.model_dump_json(indent=2), encoding='utf-8')
            os.replace(temporary, self.path)
            self.config = config
            self.revision += 1
            self.state = 'connecting' if config.mode != 'disabled' else 'disabled'
            self.rows = [blank(ch) for ch in CHANNELS]
            self.updated_at = None
            self.archive_error = False
            self.wake.set()

    def snapshot(self):
        now = time.time()
        with self.lock:
            state, source, address = self.state, self.config.mode, self.config.address
            rows, last_update, archive_error = self.rows, self.updated_at, self.archive_error
            active = list(self.active_alarms.get(address, {}).values())
        channels = []
        for row in rows:
            sample_time = row.get('sample_at')
            entry = {**row, 'sample_at': utc(sample_time), 'last_valid_at': utc(row.get('last_valid_at'))}
            if row['quality'] == 'valid' and now - sample_time > DATA_TIMEOUT:
                entry.update(quality='stale', value=None, alarm_code=None, alarm='数据过期')
            channels.append(entry)
        valid = sum(row['quality'] == 'valid' for row in channels)
        if state in ('online', 'partial', 'demo') and not valid:
            state = 'stale'
        fresh = {row['channel']: row['alarm_code'] for row in channels
                 if source == 'live' and row['quality'] == 'valid' and row['alarm_code'] in ALARM_CODES}
        unconfirmed = [
            {'channel': event['channel'], 'gas': event['gas'], 'name': event['name'],
             'alarm_code': event['alarm_code'], 'alarm': ALARM[event['alarm_code']], 'started_at': utc(event['ts'])}
            for event in sorted(active, key=lambda event: event['channel'])
            if fresh.get(event['channel']) != event['alarm_code']
        ]
        return {'state': state, 'source': source, 'address': address, 'channels': channels,
                'valid_count': valid, 'updated_at': utc(last_update), 'archive_error': archive_error,
                'alarm_count': len(fresh), 'unconfirmed_alarms': unconfirmed,
                'unconfirmed_alarm_count': len(unconfirmed)}

    def run(self):
        current_revision = -1
        instrument = None
        last_good = {}
        archive_after = 0
        restored = set()
        try:
            while not self.halt.is_set():
                with self.lock:
                    self.wake.clear()
                    config, revision = self.config, self.revision
                if revision != current_revision:
                    self.release(instrument)
                    instrument = None
                    last_good.clear()
                    current_revision, archive_after = revision, 0
                restore_failed = False
                if config.address not in restored:
                    try:
                        saved = self.history.unresolved(config.address)
                        with self.lock:
                            active = self.active_alarms.setdefault(config.address, {})
                            for event in saved:
                                channel = event['channel']
                                if config.mode != 'live' or channel not in last_good:
                                    active.setdefault(channel, event)
                            if revision == self.revision and config.mode == 'disabled':
                                self.archive_error = False
                        restored.add(config.address)
                    except sqlite3.Error:
                        restore_failed = True
                        with self.lock:
                            if revision == self.revision:
                                self.archive_error = True
                if config.mode == 'disabled':
                    self.wake.wait(1)
                    continue
                started = time.monotonic()
                rows, state, archive_error = None, 'offline', False
                if config.mode == 'demo':
                    rows, state = demonstration(), 'demo'
                else:
                    try:
                        if instrument is None:
                            instrument = self.opener(config)
                        rows, responded = self.read_cycle(instrument)
                        valid = sum(row['quality'] == 'valid' for row in rows)
                        state = 'online' if valid == len(CHANNELS) else 'partial' if responded else 'offline'
                        if not responded:
                            self.release(instrument)
                            instrument = None
                    except ImportError:
                        state = 'driver_missing'
                    except (OSError, ValueError):
                        self.release(instrument)
                        instrument = None
                now = time.time()
                rows = rows or [blank(ch) for ch in CHANNELS]
                for row in rows:
                    ch = row['channel']
                    if row['quality'] == 'valid':
                        last_good[ch] = row.copy()
                    if ch in last_good:
                        previous = last_good[ch]
                        for key in ('gas', 'name', 'unit', 'digits', 'low', 'high'):
                            row.setdefault(key, previous[key])
                        row['last_value'], row['last_valid_at'] = previous['value'], previous['sample_at']
                with self.lock:
                    if revision != self.revision:
                        continue
                    if config.mode == 'live':
                        active = self.active_alarms.setdefault(config.address, {})
                        for row in rows:
                            if row['quality'] != 'valid':
                                continue
                            channel, code = row['channel'], row['alarm_code']
                            if code == 0:
                                active.pop(channel, None)
                            elif code in ALARM_CODES:
                                existing = active.get(channel)
                                if not existing or (existing['alarm_code'], existing['gas']) != (code, row['gas']):
                                    active[channel] = {key: row[key] for key in ('channel', 'gas', 'name', 'alarm_code')}
                                    active[channel]['ts'] = row['sample_at']
                    self.rows, self.state, self.updated_at = rows, state, now
                if config.mode == 'live' and any(row['quality'] == 'valid' for row in rows):
                    try:
                        self.history.record(config.address, rows, now >= archive_after)
                        if now >= archive_after:
                            archive_after = now + SAMPLE_SAVE_PERIOD
                    except sqlite3.Error:
                        archive_error = True
                        if not self.archive_error:
                            LOG.exception('Gas reading could not be stored')
                with self.lock:
                    if revision == self.revision:
                        self.archive_error = restore_failed or archive_error or (self.archive_error and state == 'offline')
                delay = 2.0 if state in ('offline', 'driver_missing') else max(0.05, 1.0 - (time.monotonic() - started))
                self.wake.wait(delay)
        finally:
            self.release(instrument)

    def read_cycle(self, instrument):
        rows = []
        responded = 0
        for channel in CHANNELS:
            if self.wake.is_set() or self.halt.is_set():
                break
            try:
                registers = instrument.read_registers((channel - 1) * 32 + 5, REGISTER_COUNT, functioncode=3)
                responded += 1
                rows.append(decode_channel(channel, registers))
            except (OSError, ValueError, struct.error):
                rows.append(blank(channel))
        return rows, responded

    @staticmethod
    def release(instrument):
        if instrument is not None:
            try:
                instrument.serial.close()
            except OSError:
                LOG.warning('Unable to close gas monitor serial port')


def router(monitor, access):
    api = APIRouter(prefix='/api/gas-monitor')

    def admin(request):
        if access.settings.protected:
            if access.is_admin(request.scope.get('access_user')):
                return
        elif request.client and request.client.host in {'127.0.0.1', '::1'}:
            return
        raise HTTPException(403, '需要巡检平台管理员权限')

    @api.get('/status')
    def status():
        return monitor.snapshot()

    @api.get('/config')
    def configuration(request: Request):
        from serial.tools import list_ports
        admin(request)
        with monitor.lock:
            config = monitor.config.model_dump()
        ports = [{'port': p.device, 'description': p.description} for p in list_ports.comports(include_links=True)]
        return {'config': config, 'ports': sorted(ports, key=lambda port: port['port'])}

    @api.post('/config')
    def save_config(request: Request, config: GasConfig):
        admin(request)
        try:
            monitor.configure(config)
        except OSError as exc:
            raise HTTPException(503, '气体监测配置保存失败') from exc
        if access.settings.protected:
            access.store.audit(request.scope['access_user']['username'], 'gas_monitor_config', access.settings.device)
        return {'ok': True}

    def query(table, channel, start, end, limit):
        if any(value is not None and value.utcoffset() is None for value in (start, end)):
            raise HTTPException(422, '查询时间需要时区')
        if start and end and start > end:
            raise HTTPException(422, '开始时间应早于结束时间')
        try:
            return monitor.history.query(table, channel, start.timestamp() if start else None,
                                         end.timestamp() if end else None, limit)
        except sqlite3.Error as exc:
            raise HTTPException(503, '气体历史库暂不可读') from exc

    @api.get('/history')
    def history(channel: int | None = Query(None, ge=1, le=6), start: datetime | None = None,
                end: datetime | None = None, limit: int = Query(500, ge=1, le=2000)):
        return {'records': query('samples', channel, start, end, limit), 'limit': limit}

    @api.get('/alarms')
    def alarms(channel: int | None = Query(None, ge=1, le=6), start: datetime | None = None,
               end: datetime | None = None, limit: int = Query(500, ge=1, le=2000)):
        return {'records': query('alarms', channel, start, end, limit), 'limit': limit}

    @api.get('/export.csv')
    def export(channel: int | None = Query(None, ge=1, le=6), start: datetime | None = None,
               end: datetime | None = None, kind: Literal['history', 'alarms'] = 'history'):
        alarm_export = kind == 'alarms'
        records = query('alarms' if alarm_export else 'samples', channel, start, end, 50001)
        if len(records) > 50000:
            raise HTTPException(413, '记录超过 50000 条，请缩小导出时间范围')
        stream = io.StringIO()
        writer = csv.writer(stream)
        tail = ['end_at'] if alarm_export else ['low', 'high']
        keys = ['sample_at', 'address', 'channel', 'gas', 'name', 'value', 'unit', 'alarm', *tail]
        writer.writerow(['记录时间（UTC）', '从站地址', '通道', '气体代号', '气体', '浓度', '单位', '报警状态',
                         *(['结束时间（UTC）'] if alarm_export else ['低报点', '高报点'])])
        writer.writerows([row[key] for key in keys] for row in reversed(records))
        return Response('\ufeff' + stream.getvalue(), media_type='text/csv',
                        headers={'Content-Disposition': f'attachment; filename=gas-{kind}.csv'})

    return api
