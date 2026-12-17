const wsProtocol = location.protocol === 'https:' ? 'wss:' : 'ws:';
const MYAPP_FRONTEND_VERSION = 'doc8-refresh-progress-20260724-001';
const wsUrl = `${wsProtocol}//${location.host}/ws`;
let ws = null;
let isBusy = false;
let stopRequested = false;
let streamingAssistant = null;
let streamingTimer = null;
let streamingQueue = '';
let streamingStarted = false;
let summaryActive = false;
let currentSummaryBody = null;
let currentTaskText = '';
let resultLines = [];
let currentOverlayUrl = '';
let reportReadyForCurrentTask = false;
const overviewConn = document.getElementById('overviewConn');
const overviewTask = document.getElementById('overviewTask');
const overviewStep = document.getElementById('overviewStep');
const overviewLastLog = document.getElementById('overviewLastLog');
const activityDot = document.getElementById('activityDot');
const activityText = document.getElementById('activityText');
const compactFeedBody = document.getElementById('compactFeedBody');
const transcriptBox = document.getElementById('transcriptBox');
const taskTypeLabel = document.getElementById('taskTypeLabel');
const taskChips = Array.from(document.querySelectorAll('.task-chip'));
const reportDownloadBtn = document.getElementById('reportDownloadBtn');
const mapTaskLabel = document.getElementById('mapTaskLabel');
const activeRoutePath = document.getElementById('activeRoutePath');
const robotMarker = document.getElementById('robotMarker');
const cameraFeedImg = document.getElementById('cameraFeedImg');
const cameraFeedVideo = document.getElementById('cameraFeedVideo');
const cameraPlaceholder = document.getElementById('cameraPlaceholder');
const cameraStatusText = document.getElementById('cameraStatusText');
const patrolProgressPanel = document.querySelector('.patrol-progress');
const progressLabel = document.getElementById('progressLabel');
const progressPercent = document.getElementById('progressPercent');
const progressFill = document.getElementById('progressFill');
const progressTrackPoints = document.getElementById('progressTrackPoints');
const progressPoints = document.getElementById('progressPoints');
const routePresets = {
  patrol: {
    label: '巡检轨迹',
    path: 'M60 230 C130 190 155 115 235 120 S360 170 450 70',
    marker: [60, 230],
  },
  navigation: {
    label: '导航路径',
    path: 'M78 220 L172 170 L250 205 L365 120 L460 122',
    marker: [78, 220],
  },
  detection: {
    label: '检测地点',
    path: 'M78 230 L185 135 M185 135 L315 155',
    marker: [185, 135],
  },
};
const patrolProgressPlans = {
  patrol: ['T1', 'T2', 'T3', 'T4'],
  patrol6: ['T1', 'T2', 'T3', 'T4', 'T5', 'T6'],
  patrol8: ['T1', 'T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'T8'],
  patrol104: ['T1', 'T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'T8', 'T9', 'T10'],
  patrol110: ['T1', 'T2', 'T3', 'T4', 'T5', 'T6', 'T7', 'T8', 'T9'],
  navigation: ['起点', '导航点1', '导航点2', '目标点'],
  detection: ['采集', '检测', '分析', '结果'],
};
let progressTimer = null;
let progressCompleteTimer = null;
let progressType = 'patrol';
let progressStep = 0;
let progressVisible = false;
let progressHasRuntimePoints = false;

function nowTime() {
  return new Date().toLocaleTimeString('zh-CN', { hour12: false });
}

function setOverview(el, text, state = '') {
  if (!el) return;
  el.textContent = text || '';
  el.className = `ops-value ${state || 'muted'}`;
}

function setActivity(text, state = '') {
  if (activityDot) activityDot.className = `activity-dot ${state || ''}`;
  if (activityText) activityText.textContent = text || '系统待命';
}

function addCompactEvent(text, state = '') {
  if (!compactFeedBody || !text) return;

  const row = document.createElement('div');
  row.className = `compact-event ${state || ''}`;
  const time = document.createElement('time');
  time.textContent = nowTime();
  const span = document.createElement('span');
  span.textContent = text;
  row.append(time, span);
  compactFeedBody.innerHTML = '';
  compactFeedBody.appendChild(row);
}

function recordStatus(text, state = '') {
  setActivity(text, state);
  addCompactEvent(text, state);
}

function setTranscriptText(text, muted = false) {
  if (!transcriptBox) return;
  const safe = text || '语音识别文本会显示在这里';
  transcriptBox.innerHTML = `<span class="${muted ? 'placeholder' : 'text'}"></span>`;
  transcriptBox.firstElementChild.textContent = safe;
}

function compactText(text, limit = 42) {
  const clean = String(text || '').replace(/\s+/g, ' ').trim();
  if (!clean) return '暂无日志';
  return clean.length > limit ? clean.slice(0, limit - 1) + '…' : clean;
}

function classifyTask(text) {
  const value = String(text || '');
  if (/状态|电量|查询|查一下|本体/.test(value)) return 'status';
  if (/积水|声觉|放电|局放|声音|噪声|异响|震动|振动|机械臂|检测/.test(value)) return 'detection';
  if (/导航|转向|转弯|上二楼|一楼到二楼|去/.test(value)) return 'navigation';
  if (/巡检|巡视|路线|104|110|侧门|全屋/.test(value)) return 'patrol';
  return 'patrol';
}

function progressPlanFromText(text) {
  const value = String(text || '');
  if (/状态|电量|查询|查一下|本体/.test(value)) return 'none';
  if (/侧门巡检01-06|巡检01|全屋|一到六/.test(value)) return 'patrol6';
  if (/104/.test(value)) return 'patrol104';
  if (/110/.test(value)) return 'patrol110';
  if (/一楼到二楼|上二楼/.test(value)) return 'patrol8';
  if (/侧门/.test(value)) return 'patrol6';
  if (/巡检|巡视|路线/.test(value)) return 'patrol';
  if (/积水|声觉|放电|局放|震动|振动|机械臂|检测/.test(value)) return 'detection';
  if (/导航|转向|转弯|上二楼|一楼到二楼|去/.test(value)) return 'navigation';
  return 'none';
}

function progressPointPosition(index, total) {
  if (total <= 1) return 50;
  return 18 + (index * 64) / (total - 1);
}

function clearProgressTimers() {
  if (progressTimer) clearInterval(progressTimer);
  if (progressCompleteTimer) clearTimeout(progressCompleteTimer);
  progressTimer = null;
  progressCompleteTimer = null;
}

function displayProgressPointLabel(point, index) {
  if (point && typeof point === 'object') {
    const label = String(point.label || '').trim();
    return label || `T${index + 1}`;
  }
  const text = String(point || '').trim();
  const numbered = text.match(/(?:巡检点|点位|T)\s*0*(\d+)/i);
  if (numbered) return `T${Number(numbered[1])}`;
  return text || `T${index + 1}`;
}

function setRuntimeProgressPoints(points) {
  const safePoints = Array.isArray(points)
    ? points.map((point, index) => {
        if (point && typeof point === 'object') {
          return {
            label: displayProgressPointLabel(point, index),
            kind: String(point.kind || '检测任务').trim() || '检测任务',
            name: String(point.name || point.label || '').trim(),
          };
        }
        return {
          label: displayProgressPointLabel(point, index),
          kind: '',
          name: String(point || '').trim(),
        };
      }).filter(point => point.label)
    : [];
  if (!safePoints.length) return 'none';
  patrolProgressPlans.runtime = safePoints;
  progressHasRuntimePoints = true;
  return 'runtime';
}

function keepProgressMoving(type = progressType) {
  if (!patrolProgressPlans[type]) return;
  if (progressTimer) clearInterval(progressTimer);
  progressTimer = setInterval(() => {
    const total = patrolProgressPlans[type]?.length || 0;
    if (!total || progressStep >= total - 1) {
      clearInterval(progressTimer);
      progressTimer = null;
      return;
    }
    renderProgress(type, progressStep + 1, false);
  }, 1600);
}

function renderProgress(type = progressType, step = progressStep, done = false) {
  if (type === 'none') {
    progressVisible = false;
    progressType = 'none';
    progressStep = 0;
    if (progressPercent) progressPercent.textContent = '--';
    if (progressFill) progressFill.style.width = '0%';
    if (progressFill?.parentElement) {
      progressFill.parentElement.style.setProperty('--progress', '0%');
      progressFill.parentElement.classList.remove('is-running', 'is-complete');
    }
    if (progressTrackPoints) progressTrackPoints.innerHTML = '';
    if (progressPoints) {
      progressPoints.className = 'progress-points is-empty';
      progressPoints.textContent = '';
    }
    return;
  }
  progressVisible = true;
  progressType = patrolProgressPlans[type] ? type : 'patrol';
  const points = patrolProgressPlans[progressType];
  const safeStep = Math.max(0, Math.min(step, points.length));
  progressStep = safeStep;
  const percent = done ? 100 : Math.round((safeStep / points.length) * 100);
  if (progressPercent) progressPercent.textContent = `${percent}%`;
  if (progressFill) progressFill.style.width = `${percent}%`;
  if (progressFill?.parentElement) {
    progressFill.parentElement.style.setProperty('--progress', `${percent}%`);
    progressFill.parentElement.classList.toggle('is-running', !done && percent > 0 && percent < 100);
    progressFill.parentElement.classList.toggle('is-complete', done || percent >= 100);
  }
  if (progressTrackPoints) {
    progressTrackPoints.innerHTML = '';
    points.forEach((point, index) => {
      const label = displayProgressPointLabel(point, index);
      const kind = point && typeof point === 'object' ? String(point.kind || '') : '';
      const name = point && typeof point === 'object' ? String(point.name || '') : String(point || '');
      const marker = document.createElement('span');
      marker.className = 'track-point';
      const pos = progressPointPosition(index, points.length);
      marker.style.left = `${pos}%`;
      if (done || index < safeStep) marker.classList.add('done');
      if (!done && index === Math.max(0, safeStep - 1) && safeStep > 0) marker.classList.add('active');
      marker.title = [label, kind, name].filter(Boolean).join(' · ');
      progressTrackPoints.appendChild(marker);
    });
  }
  if (progressPoints) {
    progressPoints.className = 'progress-points';
    progressPoints.innerHTML = '';
    points.forEach((point, index) => {
      const el = document.createElement('span');
      el.className = 'progress-point';
      const pos = progressPointPosition(index, points.length);
      el.style.left = `${pos}%`;
      if (done || index < safeStep) el.classList.add('done');
      if (!done && index === Math.max(0, safeStep - 1) && safeStep > 0) el.classList.add('active');
      const label = document.createElement('span');
      label.className = 'progress-point-label';
      label.textContent = displayProgressPointLabel(point, index);
      el.appendChild(label);
      if (point && typeof point === 'object' && point.kind) {
        const kind = document.createElement('span');
        kind.className = 'progress-point-kind';
        kind.textContent = point.kind;
        el.appendChild(kind);
      }
      progressPoints.appendChild(el);
    });
  }
}

function resetProgress(type = 'patrol') {
  clearProgressTimers();
  progressHasRuntimePoints = type === 'runtime';
  renderProgress(type, 0, false);
}

function startSimulatedProgress(type = 'patrol') {
  if (type === 'none' || type === 'status') {
    resetProgress('none');
    return;
  }
  progressHasRuntimePoints = false;
  resetProgress(type);
  renderProgress(type, 1, false);
  keepProgressMoving(type);
}

function completeProgress(ok = true) {
  if (!ok) {
    clearProgressTimers();
    renderProgress(progressType === 'none' ? 'none' : progressType, 0, false);
    return;
  }
  if (progressTimer) clearInterval(progressTimer);
  progressTimer = null;
  if (!progressVisible || !patrolProgressPlans[progressType]) return;

  const type = progressType;
  const total = patrolProgressPlans[type].length;
  if (type === 'runtime') {
    clearProgressTimers();
    // 后端确认任务正常结束后，真实点位方案保持在完成态，不再回到 0%。
    renderProgress(type, total, true);
    return;
  }
  const finishStep = () => {
    if (progressStep >= total) {
      renderProgress(type, total, true);
      progressCompleteTimer = null;
      return;
    }
    const next = Math.min(progressStep + 1, total);
    renderProgress(type, next, next >= total);
    progressCompleteTimer = setTimeout(finishStep, 420);
  };
  if (progressCompleteTimer) clearTimeout(progressCompleteTimer);
  finishStep();
}

function runProgressDemo(kind = 'patrol6') {
  const demoMap = {
    '104': 'patrol104',
    '110': 'patrol110',
    'side': 'patrol6',
    'patrol': 'patrol6',
    'detect': 'detection',
    'status': 'none',
  };
  const type = demoMap[kind] || kind;
  if (type === 'none') {
    resetProgress('none');
    return;
  }
  resetProgress(type);
  const total = patrolProgressPlans[type]?.length || 4;
  let step = 0;
  const tick = () => {
    step += 1;
    renderProgress(type, step, step >= total);
    if (step < total) setTimeout(tick, 900);
  };
  setTimeout(tick, 300);
}

function setTaskType(type, showPresetProgress = true) {
  const safeType = routePresets[type] ? type : 'patrol';
  const preset = routePresets[safeType];
  taskChips.forEach(chip => chip.classList.toggle('active', chip.dataset.taskType === safeType));
  if (taskTypeLabel) taskTypeLabel.textContent = preset.label;
  if (mapTaskLabel) mapTaskLabel.textContent = preset.label;
  if (activeRoutePath) activeRoutePath.setAttribute('d', preset.path);
  if (robotMarker) {
    robotMarker.setAttribute('cx', preset.marker[0]);
    robotMarker.setAttribute('cy', preset.marker[1]);
  }
  ['legendPatrol', 'legendNav', 'legendDetect'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    const key = id === 'legendPatrol' ? 'patrol' : id === 'legendNav' ? 'navigation' : 'detection';
    el.classList.toggle('active', key === safeType);
  });
  if (!isBusy && showPresetProgress) renderProgress(safeType, 0, false);
}

function updateDogStatusFromLine(text) {
  const line = String(text || '').trim();
  const pairs = [
    [/电量[:：]\\s*([^，,\\s]+)/, 'dogBattery'],
    [/运动状态[:：]\\s*(.+)/, 'dogMotion'],
    [/定位状态[:：]\\s*(.+)/, 'dogLocation'],
    [/当前坐标[:：]\\s*(.+)/, 'dogCoord'],
  ];
  pairs.forEach(([pattern, id]) => {
    const match = line.match(pattern);
    if (match) {
      const el = document.getElementById(id);
      if (el) el.textContent = compactText(match[1], 18);
    }
  });
}

function updateDetectionFromLine(text) {
  const line = String(text || '');
  const water = line.match(/(?:积水比例|积水|图像结果).*?(-?\\d+(?:\\.\\d+)?)\\s*(?:%|百分比)?/);
  if (water) {
    const waterTextOutput = document.getElementById('waterTextOutput');
    if (waterTextOutput) waterTextOutput.textContent = `文字结果：${compactText(line, 42)}`;
  }
  if (/积水|漏水|水位|图像结果/.test(line)) {
    const status = document.getElementById('waterStatus');
    if (status) status.textContent = /异常|预警|超标|失败/.test(line) ? '需关注' : '正常';
  }
}

function setWaterResultImage(url = '', emptyMessage = '暂无检测图') {
  currentOverlayUrl = url
    ? `${url}${url.includes('?') ? '&' : '?'}t=${Date.now()}`
    : '';
  for (const [imageId, hintId] of [
    ['waterOverlayImg', 'waterImageHint'],
    ['homeWaterImage', 'homeWaterImageHint'],
  ]) {
    const image = document.getElementById(imageId);
    const hint = document.getElementById(hintId);
    image.hidden = true;
    hint.hidden = false;
    hint.textContent = currentOverlayUrl ? '正在加载检测图…' : emptyMessage;
    image.onload = () => {
      if (!image.naturalWidth) return;
      image.hidden = false;
      hint.hidden = true;
    };
    image.onerror = () => {
      image.hidden = true;
      hint.hidden = false;
      hint.textContent = '检测图加载失败';
    };
    if (currentOverlayUrl) image.src = currentOverlayUrl;
    else image.removeAttribute('src');
  }
}

function applyResultPayload(data) {
  if (!data || typeof data !== 'object') return;
  if (data.task === '积水检测' && (data.status === 'error' || data.is_normal === null)) {
    setWaterResultImage('', '暂无本次检测图');
    document.getElementById('waterTextOutput').textContent = '检测未完成：' + (data.conclusion || '请检查云台连接');
    return;
  }
  if (data.task === '积水检测') {
    const waterTextOutput = document.getElementById('waterTextOutput');
    const isAbnormal = data.is_normal === false || data.status === 'abnormal';
    if (waterTextOutput) {
      const result = isAbnormal ? '有积水' : '无积水';
      const status = isAbnormal ? '异常' : '正常';
      const point = data.point || 'T1';
      const details = data.conclusion || (data.puddle_percent ? `占比 ${data.puddle_percent}` : '检测完成');
      waterTextOutput.textContent = `结果：${result}；状态：${status}；点位：${point}；${details}`;
    }
    setWaterResultImage(data.overlay_url);
  }
}

function enableReportDownload(url, detailed = false) {
  if (!reportDownloadBtn) return;
  reportDownloadBtn.href = url || '/api/report/latest.pdf';
  reportDownloadBtn.classList.remove('disabled');
  reportDownloadBtn.setAttribute('aria-disabled', 'false');
  reportDownloadBtn.textContent = detailed ? '下载详细PDF报告' : '下载PDF报告';
  reportReadyForCurrentTask = true;
}

function resetReportDownload() {
  if (!reportDownloadBtn) return;
  reportDownloadBtn.href = '/api/report/latest.pdf';
  reportDownloadBtn.classList.add('disabled');
  reportDownloadBtn.setAttribute('aria-disabled', 'true');
  reportDownloadBtn.textContent = '下载PDF报告';
  reportReadyForCurrentTask = false;
}

taskChips.forEach(chip => {
  chip.addEventListener('click', () => {
    setTaskType(chip.dataset.taskType, false);
    resetProgress('none');
  });
});

function resetWaterDetection() {
  const waterTextOutput = document.getElementById('waterTextOutput');
  if (waterTextOutput) waterTextOutput.textContent = '文字结果：检测中';
  setWaterResultImage('', '等待本次检测图');
}

function clearDetectionPanels() {
  const waterTextOutput = document.getElementById('waterTextOutput');
  if (waterTextOutput) waterTextOutput.textContent = '文字结果：待检测';
  setWaterResultImage();
}

function resetDetectionPanelsForTask(text) {
  if (/积水|漏水|水位|图像/.test(String(text || ''))) resetWaterDetection();
}

function extractResultLine(text) {
  const line = String(text || '').trim();
  if (!line || /^[-=]+$/.test(line)) return '';
  if (line.startsWith('[STATUS]')) return '';
  if (line.startsWith('RESULT ')) {
    try {
      const data = JSON.parse(line.slice(7));
      return data.conclusion ? `${data.task || '检测结果'}：${data.conclusion}` : line;
    } catch (e) {
      return line;
    }
  }
  const prefixes = [
    '电量:', '电压:', '运动状态:', '控制模式:', '定位状态:', '当前坐标:',
    '当前航向:', '步态:', 'ErrorCode:', '执行结果:', '状态详情:', '✅', '❌'
  ];
  return prefixes.some(prefix => line.startsWith(prefix)) ? line : '';
}

function collectResultLine(text) {
  const raw = String(text || '').trim();
  if (raw.startsWith('RESULT ')) {
    try {
      applyResultPayload(JSON.parse(raw.slice(7)));
    } catch (e) {}
  }
  const line = extractResultLine(text);
  if (!line) return;
  if (!resultLines.includes(line)) resultLines.push(line);
}

function addResultMessage(title, lines, ok = true) {
  if (!lines || !lines.length) return;
  const area = document.getElementById('assistantArea');
  const div = document.createElement('div');
  div.className = `assistant-msg result-msg ${ok ? 'ok' : 'error'}`;

  const titleEl = document.createElement('span');
  titleEl.className = 'result-title';
  titleEl.textContent = title;
  const bodyEl = document.createElement('span');
  bodyEl.className = 'result-body';
  bodyEl.textContent = lines.join('\n');

  div.append(titleEl, bodyEl);
  if (currentOverlayUrl) {
    const img = document.createElement('img');
    img.src = currentOverlayUrl;
    img.alt = '积水检测叠加图';
    img.style.maxWidth = '100%';
    img.style.maxHeight = '260px';
    img.style.marginTop = '10px';
    img.style.border = '1px solid rgba(0, 190, 255, .34)';
    img.style.borderRadius = '6px';
    img.style.display = 'block';
    img.onerror = () => { img.style.display = 'none'; };
    div.appendChild(img);
    currentOverlayUrl = '';
  }
  area.appendChild(div);
  scrollToBottom(area);
}

function cleanSummaryText(text) {
  return String(text || '')
    .replace(/^#{1,6}\s*/gm, '')
    .replace(/\*\*/g, '')
    .replace(/`/g, '')
    .replace(/\n{3,}/g, '\n\n')
    .trim();
}

function startSummaryMessage(title, message) {
  finishAssistantStream();
  finishSummaryMessage();
  const area = document.getElementById('assistantArea');
  const div = document.createElement('div');
  div.className = 'assistant-msg summary-msg streaming';

  const titleEl = document.createElement('span');
  titleEl.className = 'summary-title';
  titleEl.textContent = title || '任务总结';
  const bodyEl = document.createElement('span');
  bodyEl.className = 'summary-body';
  bodyEl.textContent = cleanSummaryText(message) || '总结生成中...';

  div.append(titleEl, bodyEl);
  area.appendChild(div);
  currentSummaryBody = bodyEl;
  summaryActive = true;
  scrollToBottom(area);
}

function appendSummaryText(text) {
  if (!text) return;
  const cleanText = cleanSummaryText(text);
  if (!cleanText) return;
  if (!currentSummaryBody) startSummaryMessage('任务总结', '');
  const old = currentSummaryBody.textContent.trim();
  if (!old || old === '总结生成中...' || old.startsWith('正在总结 ')) {
    currentSummaryBody.textContent = cleanText;
  } else {
    currentSummaryBody.textContent += (currentSummaryBody.textContent.endsWith('\n') ? '' : '\n') + cleanText;
  }
  scrollToBottom(currentSummaryBody);
}

function finishSummaryMessage() {
  if (!currentSummaryBody) {
    summaryActive = false;
    return;
  }
  const card = currentSummaryBody.closest('.summary-msg');
  if (card) card.classList.remove('streaming');
  currentSummaryBody = null;
  summaryActive = false;
}

// ==================== WebSocket ====================
function connectWS() {
  ws = new WebSocket(wsUrl);
  const dot = document.getElementById('statusDot');
  const connText = document.getElementById('connText');

  ws.onopen = () => {
    dot.className = 'status-dot online';
    connText.textContent = '已连接';
    setOverview(overviewConn, '已连接', 'ok');
    recordStatus('后端服务已连接', 'ok');
    document.getElementById('sendBtn').disabled = window.inspectionAccess.read_only;
  };
  ws.onclose = () => {
    dot.className = 'status-dot';
    connText.textContent = '连接断开，3秒后重连...';
    setOverview(overviewConn, '连接断开', 'error');
    recordStatus('连接断开，3秒后自动重连', 'error');
    document.getElementById('sendBtn').disabled = true;
    setTimeout(connectWS, 3000);
  };
  ws.onerror = () => {
    setOverview(overviewConn, '连接异常', 'error');
    recordStatus('WebSocket 连接异常', 'error');
    ws.close();
  };
  ws.onmessage = (evt) => {
    const msg = JSON.parse(evt.data);
    handleMessage(msg);
  };
}
connectWS();
renderProgress('none', 0, false);
const demoProgress = new URLSearchParams(location.search).get('demoProgress');
if (demoProgress && !window.inspectionAccess.read_only) runProgressDemo(demoProgress);

// ==================== 消息处理 ====================
function handleMessage(msg) {
  const assistantArea = document.getElementById('assistantArea');
  const terminal = document.getElementById('terminal');

  // 清空空提示
  if (assistantArea.querySelector('.empty-hint')) assistantArea.innerHTML = '';
  if (terminal.querySelector('.empty-hint')) terminal.innerHTML = '';

  switch (msg.type) {
    case 'connected':
    case 'status':
      recordStatus(msg.message || '状态更新', msg.type === 'connected' ? 'ok' : 'busy');
      setOverview(overviewStep, compactText(msg.message || '运行中', 28), msg.type === 'connected' ? 'ok' : 'busy');
      if (!summaryActive && (msg.message || '').includes('Claude 编排引擎已启动')) {
        startAssistantThinking();
      }
      break;

    case 'assistant':
      if (msg.text) streamAssistantText(msg.text);
      break;

    case 'summary_start':
      completeProgress(true);
      startSummaryMessage(msg.title, msg.message);
      recordStatus(msg.message || '正在生成任务总结', 'busy');
      setOverview(overviewStep, '正在生成总结', 'busy');
      break;

    case 'summary':
      appendSummaryText(msg.text);
      break;

    case 'report_ready':
      enableReportDownload(msg.url, Boolean(msg.detailed));
      recordStatus(msg.message || 'PDF报告已生成', 'ok');
      completeProgress(true);
      break;

    case 'tool_use':
      // Claude 要执行脚本了，创建一个脚本输出卡片
      finishAssistantStream();
      addToolCard(msg.command);
      setBusy(true);
      setOverview(overviewStep, compactText(`执行 ${msg.command}`, 30), 'busy');
      recordStatus(`开始执行脚本：${compactText(msg.command, 36)}`, 'busy');
      resetDetectionPanelsForTask(`${currentTaskText} ${msg.command || ''}`);
      if (progressType === 'runtime' && progressVisible) {
        clearProgressTimers();
      } else {
        startSimulatedProgress(progressPlanFromText(`${currentTaskText} ${msg.command}`));
      }
      break;

    case 'tool_result':
      // 脚本 stdout，追加到当前卡片
      appendToolOutput(msg.output);
      finishCurrentTool();
      setOverview(overviewLastLog, compactText(msg.output), 'ok');
      break;

    case 'tool_done':
      finishCurrentTool();
      recordStatus(`${msg.message || '脚本执行完成'}${msg.output_lines ? `，输出 ${msg.output_lines} 行` : ''}`, msg.exit_code === 0 ? 'ok' : 'error');
      setOverview(overviewStep, msg.exit_code === 0 ? '脚本完成，等待总结' : '脚本执行异常', msg.exit_code === 0 ? 'ok' : 'error');
      completeProgress(true);
      break;

    case 'task_progress': {
      const planType = setRuntimeProgressPoints(msg.points);
      if (planType === 'none') {
        resetProgress('none');
        break;
      }
      const step = Number.isFinite(Number(msg.step)) ? Number(msg.step) : progressStep;
      if (msg.phase === 'start') {
        resetProgress(planType);
      }
      renderProgress(planType, step, false);
      clearProgressTimers();
      break;
    }

    case 'live_log':
      // 巡检脚本实时输出（逐行推送），同时显示到左侧卡片和右侧终端
      appendLiveLog(msg.text);
      break;

    case 'result':
      recordStatus(msg.text || '收到执行结果', 'ok');
      setOverview(overviewLastLog, compactText(msg.text), 'ok');
      break;

    case 'done':
      finishAllToolCards();
      finishAssistantStream();
      finishSummaryMessage();
      setBusy(false);
      recordStatus(`${msg.message || '任务结束'}，退出码 ${msg.exit_code}${msg.output_lines ? `，输出 ${msg.output_lines} 行` : ''}`, msg.exit_code === 0 ? 'ok' : 'error');
      if (resultLines.length) {
        const title = currentTaskText.includes('状态') || currentTaskText.includes('电量')
          ? '机器人状态查询结果'
          : '任务结果';
        addResultMessage(title, resultLines, msg.exit_code === 0);
        resultLines = [];
      }
      setOverview(overviewStep, msg.message || '任务结束', msg.exit_code === 0 ? 'ok' : 'error');
      if (stopRequested || (msg.message || '').includes('停止')) {
        if (!reportReadyForCurrentTask) resetReportDownload();
        completeProgress(false);
        stopRequested = false;
      } else {
        completeProgress(msg.exit_code === 0);
      }
      break;

    case 'error':
      finishAssistantStream();
      addAssistant(`❌ ${msg.message}`);
      finishAllToolCards(false);
      setBusy(false);
      recordStatus(msg.message || '任务执行失败', 'error');
      setOverview(overviewStep, '执行异常', 'error');
      if (stopRequested) {
        if (!reportReadyForCurrentTask) resetReportDownload();
        completeProgress(false);
        stopRequested = false;
      }
      break;

    default:
      if (msg.type === 'log' && msg.text) {
        appendLiveLog(msg.text);
      } else if (msg.text) {
        addAssistant(msg.text);
      }
  }
}

// 统一的自动滚到底部函数：找到真正的滚动容器(overflow-y:auto的父级)
function scrollToBottom(el) {
  // 向上找到带 overflow-y:auto 的滚动容器
  let node = el.parentElement;
  while (node) {
    const style = getComputedStyle(node);
    if (style.overflowY === 'auto' || style.overflowY === 'scroll') {
      node.scrollTop = node.scrollHeight;
      return;
    }
    node = node.parentElement;
  }
  // 兜底：直接滚自身
  el.scrollTop = el.scrollHeight;
}

function addAssistant(text) {
  const area = document.getElementById('assistantArea');
  const div = document.createElement('div');
  div.className = 'assistant-msg';
  div.textContent = text;
  area.appendChild(div);
  scrollToBottom(area);
}

function startAssistantThinking() {
  if (streamingAssistant) return;
  const area = document.getElementById('assistantArea');
  const div = document.createElement('div');
  div.className = 'assistant-msg streaming';
  div.textContent = '思考中...';
  area.appendChild(div);
  streamingAssistant = div;
  streamingStarted = false;
  streamingQueue = '';
  scrollToBottom(area);
}

function pumpAssistantStream() {
  if (!streamingAssistant) return;
  if (!streamingQueue) {
    clearInterval(streamingTimer);
    streamingTimer = null;
    return;
  }
  const chunk = streamingQueue.slice(0, 2);
  streamingQueue = streamingQueue.slice(2);
  streamingAssistant.textContent += chunk;
  scrollToBottom(streamingAssistant);
}

function streamAssistantText(text) {
  if (!text) return;
  if (!streamingAssistant) startAssistantThinking();
  if (!streamingStarted) {
    streamingAssistant.textContent = '';
    streamingStarted = true;
  } else if (streamingAssistant.textContent && !streamingAssistant.textContent.endsWith('\n')) {
    streamingQueue += '\n';
  }
  streamingQueue += text;
  if (!streamingTimer) {
    streamingTimer = setInterval(pumpAssistantStream, 24);
  }
}

function finishAssistantStream() {
  if (streamingTimer) {
    clearInterval(streamingTimer);
    streamingTimer = null;
  }
  if (streamingAssistant) {
    if (streamingQueue) {
      if (!streamingStarted) streamingAssistant.textContent = '';
      streamingAssistant.textContent += streamingQueue;
      streamingQueue = '';
    }
    streamingAssistant.classList.remove('streaming');
    streamingAssistant = null;
    streamingStarted = false;
  }
}

let currentToolCard = null;
function addToolCard(command) {
  currentToolCard = null;
  recordStatus(`执行任务：${compactText(command, 34)}`, 'busy');
}

function markToolCardDone(card, ok = true) {
  if (!card) return;
  card.className = ok ? 'tool-card done' : 'tool-card done';
  const icon = card.querySelector('.tool-card-header .icon');
  if (icon) icon.textContent = ok ? '✓' : '!';
}

function appendToolOutput(text) {
  String(text || '').split('\n').forEach(collectResultLine);
  String(text || '').split('\n').forEach(updateDogStatusFromLine);
  String(text || '').split('\n').forEach(updateDetectionFromLine);
  if (!currentToolCard) return;
  const body = currentToolCard.querySelector('.tool-card-body');
  body.textContent += text + '\n';
  setOverview(overviewLastLog, compactText(text), 'ok');
  // 滚动左侧编排区
  scrollToBottom(currentToolCard);

  // 同时往右侧终端也写一份
  const terminal = document.getElementById('terminal');
  text.split('\n').forEach(line => {
    if (!line.trim()) return;
    const div = document.createElement('div');
    div.className = 'line info';
    if (line.startsWith('RESULT')) div.className = 'line result';
    div.textContent = line;
    terminal.appendChild(div);
  });
  scrollToBottom(terminal);
  notifyNewLog();
}
function finishCurrentTool() {
  if (currentToolCard) {
    markToolCardDone(currentToolCard);
    currentToolCard = null;
  }
}

function finishAllToolCards(ok = true) {
  document.querySelectorAll('.tool-card.running').forEach(card => markToolCardDone(card, ok));
  currentToolCard = null;
}

// 巡检脚本实时输出：逐行追加到当前卡片 + 右侧终端
function appendLiveLog(text) {
  setOverview(overviewLastLog, compactText(text), text.includes('失败') || text.includes('异常') ? 'error' : 'ok');
  collectResultLine(text);
  updateDogStatusFromLine(text);
  updateDetectionFromLine(text);
  // 写到左侧当前卡片
  if (currentToolCard) {
    const body = currentToolCard.querySelector('.tool-card-body');
    body.textContent += text + '\n';
    scrollToBottom(currentToolCard);
  }
  // 写到右侧终端
  const terminal = document.getElementById('terminal');
  if (terminal.querySelector('.empty-hint')) terminal.innerHTML = '';

  const div = document.createElement('div');
  div.className = 'line info';
  if (text.startsWith('RESULT')) div.className = 'line result';
  else if (text.includes('[TASK]')) div.className = 'line result';
  else if (text.includes('⚠') || text.includes('失败') || text.includes('异常')) div.className = 'line error';
  div.textContent = text;
  terminal.appendChild(div);
  scrollToBottom(terminal);
  notifyNewLog();
}

function setBusy(busy) {
  isBusy = busy;
  const dot = document.getElementById('statusDot');
  const sendBtn = document.getElementById('sendBtn');
  if (busy) {
    dot.className = 'status-dot busy';
    setOverview(overviewStep, '执行中', 'busy');
    // 按钮变成红色"停止任务"
    sendBtn.textContent = '⏹ 停止任务';
    sendBtn.classList.add('stop-mode');
    sendBtn.disabled = false;
  } else {
    dot.className = 'status-dot online';
    setOverview(overviewStep, '空闲', 'muted');
    sendBtn.textContent = '发送任务';
    sendBtn.classList.remove('stop-mode');
    sendBtn.disabled = false;
  }
}

// ==================== 发送任务 ====================
function sendTask(text) {
  if (window.inspectionAccess.read_only) return;
  if (!ws || ws.readyState !== WebSocket.OPEN) { alert('未连接到服务'); return; }
  if (!text || !text.trim()) return;
  const taskText = text.trim();
  currentTaskText = taskText;
  stopRequested = false;
  resultLines = [];
  reportReadyForCurrentTask = false;
  progressHasRuntimePoints = false;
  resetDetectionPanelsForTask(taskText);
  setTaskType(classifyTask(taskText), false);
  // 等后端 task_progress 给出脚本里的真实任务点，不预先展示模拟 T1-Tn。
  resetProgress('none');
  if (reportDownloadBtn) {
    reportDownloadBtn.classList.add('disabled');
    reportDownloadBtn.setAttribute('aria-disabled', 'true');
    reportDownloadBtn.textContent = '等待任务报告';
  }
  const taskMessage = { type: 'task', text: taskText };
  if (window.inspectionAccess.public_mode) taskMessage.request_id = crypto.randomUUID();
  ws.send(JSON.stringify(taskMessage));
  setBusy(true);
  setOverview(overviewTask, compactText(taskText, 32), 'busy');
  setOverview(overviewStep, '任务已下发', 'busy');
  recordStatus(`任务已下发：${compactText(taskText, 34)}`, 'busy');
  addAssistant(`你: ${taskText}`);
}

const cmdInput = document.getElementById('cmdInput');
const sendBtn = document.getElementById('sendBtn');

// 发送按钮：空闲时发送任务，运行中时停止任务
sendBtn.addEventListener('click', () => {
  if (isBusy) {
    // 运行中 -> 停止任务
    if (ws && ws.readyState === WebSocket.OPEN) {
      stopRequested = true;
      ws.send(JSON.stringify({ type: 'stop' }));
      recordStatus('已发送停止指令，正在终止当前任务', 'busy');
      setOverview(overviewStep, '正在停止', 'busy');
      completeProgress(false);
    }
    return;
  }
  sendTask(cmdInput.value);
  cmdInput.value = '';
  baseText = '';  // 发送后清空语音追加基准
});

// 回车发送（Shift+回车换行）
cmdInput.addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault();
    sendBtn.click();
  }
});

// 下拉框：选中预定义任务，填入输入框（不自动发送，用户可再编辑后回车发送）
const presetSelect = document.getElementById('presetSelect');
presetSelect.addEventListener('change', () => {
  const val = presetSelect.value;
  if (val) {
    cmdInput.value = val;
    setTaskType(classifyTask(val), false);
    resetProgress('none');
    presetSelect.value = '';
    cmdInput.focus();
    // 光标移到末尾
    cmdInput.setSelectionRange(cmdInput.value.length, cmdInput.value.length);
  }
});

// ==================== 右侧任务输出面板 状态管理 ====================
const mainEl = document.getElementById('main');
const logPanelEl = document.getElementById('logPanel');
const terminalEl = document.getElementById('terminal');
const floatLogBtn = document.getElementById('floatLogBtn');
const logCollapseBtn = document.getElementById('logCollapseBtn');
const logResizer = document.getElementById('logResizer');
const clearLogBtn = document.getElementById('clearLogBtn');
const logUnreadBadge = document.getElementById('logUnreadBadge');

let isLogPanelOpen = false;
let unreadLogCount = 0;
let isResizingLogPanel = false;
const LOG_PANEL_MIN = 320;
const LOG_PANEL_DEFAULT = 420;
const LOG_PANEL_MAX_RATIO = 0.5;

function setLogPanelWidth(width, persist = true) {
  const maxW = Math.floor(window.innerWidth * LOG_PANEL_MAX_RATIO);
  const safeWidth = Math.max(LOG_PANEL_MIN, Math.min(maxW, width));
  document.documentElement.style.setProperty('--log-panel-width', safeWidth + 'px');
  if (persist) localStorage.setItem('patrol-log-panel-width', String(safeWidth));
}

function updateUnreadBadge() {
  if (unreadLogCount <= 0) {
    logUnreadBadge.hidden = true;
    logUnreadBadge.textContent = '0';
    return;
  }
  logUnreadBadge.hidden = false;
  logUnreadBadge.textContent = unreadLogCount > 99 ? '99+' : String(unreadLogCount);
}

function notifyNewLog(count = 1) {
  if (isLogPanelOpen) return;
  unreadLogCount += Math.max(1, Number(count) || 1);
  updateUnreadBadge();
}

function clearUnreadLogs() {
  unreadLogCount = 0;
  updateUnreadBadge();
}

function setLogPanelOpen(open, persist = true) {
  isLogPanelOpen = Boolean(open);
  mainEl.classList.toggle('expanded', isLogPanelOpen);
  document.body.classList.toggle('log-panel-open', isLogPanelOpen);
  floatLogBtn.classList.toggle('active', isLogPanelOpen);
  floatLogBtn.setAttribute('aria-expanded', String(isLogPanelOpen));
  logPanelEl.setAttribute('aria-hidden', String(!isLogPanelOpen));
  if (persist) localStorage.setItem('patrol-log-panel-open', String(isLogPanelOpen));
  if (isLogPanelOpen) {
    clearUnreadLogs();
    setTimeout(() => { terminalEl.scrollTop = terminalEl.scrollHeight; }, 260);
  }
}

// 悬浮按钮切换
floatLogBtn.addEventListener('click', () => setLogPanelOpen(!isLogPanelOpen));
// 面板关闭按钮
logCollapseBtn.addEventListener('click', () => { setLogPanelOpen(false); floatLogBtn.focus(); });
// 清空日志按钮(只清空显示，不影响后端和WebSocket)
clearLogBtn.addEventListener('click', () => {
  terminalEl.innerHTML = '<div class="empty-hint">尚无任务输出</div>';
  clearUnreadLogs();
});
// 待定功能按钮(预留接口)
document.getElementById('floatFeatureBtn').addEventListener('click', () => { /* TODO */ });

// 拖动分隔条调整宽度
logResizer.addEventListener('pointerdown', (event) => {
  if (!isLogPanelOpen) return;
  isResizingLogPanel = true;
  document.body.classList.add('is-resizing');
  logResizer.setPointerCapture(event.pointerId);
  event.preventDefault();
});
logResizer.addEventListener('pointermove', (event) => {
  if (!isResizingLogPanel) return;
  const newWidth = window.innerWidth - event.clientX;
  setLogPanelWidth(newWidth, false);
});
logResizer.addEventListener('pointerup', () => {
  if (isResizingLogPanel) {
    isResizingLogPanel = false;
    document.body.classList.remove('is-resizing');
    // 拖完保存宽度
    const cur = getComputedStyle(document.documentElement).getPropertyValue('--log-panel-width');
    localStorage.setItem('patrol-log-panel-width', cur);
  }
});
logResizer.addEventListener('dblclick', () => setLogPanelWidth(LOG_PANEL_DEFAULT));

// 恢复 localStorage 保存的状态
setLogPanelWidth(Number(localStorage.getItem('patrol-log-panel-width')) || LOG_PANEL_DEFAULT, false);
setLogPanelOpen(localStorage.getItem('patrol-log-panel-open') === 'true', false);

// ==================== 语音识别 (科大讯飞 流式 边说边出字) ====================
// 流程：边录音(ScriptProcessor采PCM) -> 边通过 /ws/recognize 发后端
//       -> 后端转发讯飞流式听写 -> 增量文字实时回填输入框。
// 不再依赖浏览器 Web Speech API / Google 服务器，国内识别更精准，且边说边出字。
let isRecording = false;
let baseText = '';           // 本次点击前输入框已有内容，识别结果追加在它后面
let micTimeout = null;       // 录音最长时长定时器
let silenceTimer = null;     // 静音检测定时器(说完话停顿2秒自动结束)
let micReady = true;         // 防止快速重复点击的冷却标志
const MIC_MAX_SECONDS = 30;  // 最长录音30秒(允许多句)
const SILENCE_MS = 2000;     // 说话停顿超过2秒自动结束
const SILENCE_RMS = 180;     // 静音判定阈值(低于此音量算没说话)
const NO_SPEECH_MS = 6000;   // 一直没检测到说话时的自动结束时间

const micBtn = document.getElementById('micBtn');

// ---- 录音相关 ----
let audioCtx = null;
let mediaStream = null;
let workletNode = null;
let recWs = null;            // 到后端 /ws/recognize 的WebSocket
let currentText = '';        // 本次识别累计的文字(实时更新)
let recordingStartedAt = 0;
let lastVoiceAt = 0;
let heardVoice = false;
let micStartEpoch = 0;

async function startMicRecording() {
  if (window.inspectionAccess.read_only) return;
  const startEpoch = ++micStartEpoch;
  try {
    // 1. 请求麦克风权限
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
      }
    });
    if (startEpoch !== micStartEpoch) {
      mediaStream.getTracks().forEach(track => track.stop());
      mediaStream = null;
      return;
    }

    // 2. 创建 AudioContext(浏览器默认采样率，录音时重采样到16k)
    audioCtx = new AudioContext();
    if (audioCtx.state === 'suspended') {
      try { await audioCtx.resume(); } catch (e) {}
    }
    const actualSampleRate = audioCtx.sampleRate;
    const source = audioCtx.createMediaStreamSource(mediaStream);

    // 录音回调：收到16k PCM后发后端+静音检测
    function onPcmData(pcm16Buffer) {
      if (recWs && recWs.readyState === WebSocket.OPEN) {
        recWs.send(pcm16Buffer);
      }
      // 静音检测：持续计算音量。说话后停顿超过2秒自动结束；
      // 如果一直没检测到有效说话，6秒后也自动结束，避免录音挂住。
      const samples = new Int16Array(pcm16Buffer);
      let sum = 0;
      for (let i = 0; i < samples.length; i++) sum += samples[i] * samples[i];
      const rms = Math.sqrt(sum / Math.max(1, samples.length));
      const now = Date.now();
      if (rms > SILENCE_RMS) {
        heardVoice = true;
        lastVoiceAt = now;
      }
      if (!isRecording) return;
      if (heardVoice && now - lastVoiceAt > SILENCE_MS) {
        stopMicRecording('检测到停顿，已结束录音。可继续点麦克风追加，或直接点发送');
      } else if (!heardVoice && now - recordingStartedAt > NO_SPEECH_MS) {
        stopMicRecording('未检测到持续说话，已自动结束录音');
      }
    }

    // 3. 用 ScriptProcessorNode 录音(所有浏览器原生支持，重采样到16k)
    const processor = audioCtx.createScriptProcessor(4096, 1, 1);
    const ratio = 16000 / actualSampleRate;
    processor.onaudioprocess = (e) => {
      const input = e.inputBuffer.getChannelData(0);
      const outLen = Math.floor(input.length * ratio);
      const pcm16 = new Int16Array(outLen);
      for (let i = 0; i < outLen; i++) {
        const si = i / ratio;
        const i0 = Math.floor(si);
        const i1 = Math.min(i0 + 1, input.length - 1);
        const f = si - i0;
        let s = input[i0] * (1 - f) + input[i1] * f;
        if (s > 1) s = 1;
        if (s < -1) s = -1;
        pcm16[i] = s < 0 ? s * 0x8000 : s * 0x7FFF;
      }
      onPcmData(pcm16.buffer);
    };
    source.connect(processor);
    processor.connect(audioCtx.destination);
    workletNode = processor;  // 统一用 workletNode 变量引用，便于停止时断开

    currentText = '';

    // 4. 录音就绪后才建识别WebSocket，onopen里立即发start(连接建立即有数据)
    recWs = new WebSocket(`${wsProtocol}//${location.host}/ws/recognize`);
    recWs.onopen = () => {
      if (startEpoch !== micStartEpoch) { recWs.close(); return; }
      recWs.send(JSON.stringify({ type: 'start' }));
      isRecording = true;
      recordingStartedAt = Date.now();
      lastVoiceAt = recordingStartedAt;
      heardVoice = false;
      micBtn.classList.add('recording');
      micBtn.textContent = '⏹';
      cmdInput.placeholder = '正在聆听... 边说边出字，停顿2秒自动结束';
      setTranscriptText('正在聆听...', true);
      if (micTimeout) clearTimeout(micTimeout);
      micTimeout = setTimeout(() => {
        if (isRecording) {
          stopMicRecording('录音超时已自动停止，可继续点麦克风追加，或直接点发送');
        }
      }, MIC_MAX_SECONDS * 1000);
    };
    recWs.onerror = (e) => {
      console.error('[WS] recognize连接错误', e);
      addAssistant('⚠️ 无法连接识别服务');
      recordStatus('语音识别服务连接失败', 'error');
      setTranscriptText('语音识别服务连接失败', true);
      resetMicUI();
      micReady = true;
    };
    recWs.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === 'result') {
          currentText = msg.text || '';
          const sep = baseText && !baseText.endsWith(' ') ? ' ' : '';
          cmdInput.value = baseText + sep + currentText;
          setTranscriptText(currentText, !currentText);
          if (!msg.final) {
            cmdInput.placeholder = '正在识别... ' + currentText;
          }
        } else if (msg.type === 'done') {
          finishRecordingUI();
        } else if (msg.type === 'error') {
          addAssistant(`⚠️ 语音识别失败: ${msg.message}`);
          recordStatus(`语音识别失败：${msg.message}`, 'error');
          cmdInput.placeholder = '识别失败，可改用打字输入或再试';
          setTranscriptText(`识别失败：${msg.message}`, true);
          finishRecordingUI();
        } else if (msg.type === 'status') {
          recordStatus(msg.message || '语音识别状态更新', 'busy');
        }
      } catch (e) {}
    };

    micReady = false;
  } catch (e) {
    console.error('启动录音失败:', e);
    resetMicUI();
    micReady = true;
    if (e.name === 'NotAllowedError') {
      addAssistant('⚠️ 麦克风权限被拒绝，请点击地址栏左侧锁图标，允许麦克风后重试');
      recordStatus('麦克风权限被拒绝', 'error');
      cmdInput.placeholder = '麦克风权限被拒绝，请在地址栏左侧允许麦克风权限';
    } else {
      addAssistant(`⚠️ 录音启动失败: ${e.message || e.name}`);
      recordStatus(`录音启动失败：${e.message || e.name}`, 'error');
      cmdInput.placeholder = '录音启动失败，可改用打字输入';
    }
  }
}

function resetMicUI() {
  isRecording = false;
  micBtn.classList.remove('recording');
  micBtn.textContent = '🎤';
  if (micTimeout) { clearTimeout(micTimeout); micTimeout = null; }
  if (silenceTimer) { clearTimeout(silenceTimer); silenceTimer = null; }
}

function finishRecordingUI() {
  // 识别完全结束后的UI收尾
  micReady = true;
  if (currentText) {
    const sep = baseText && !baseText.endsWith(' ') ? ' ' : '';
    cmdInput.value = baseText + sep + currentText;
    baseText = cmdInput.value;
    cmdInput.placeholder = '已识别，可继续点麦克风追加，或直接点发送';
    recordStatus('语音识别完成，文字已填入输入框', 'ok');
  } else {
    cmdInput.placeholder = '未识别到内容，可再点麦克风重试或改用打字';
    setTranscriptText('未识别到内容，可再点麦克风重试', true);
    recordStatus('语音识别结束，未识别到内容', 'error');
  }
  cmdInput.focus();
}

async function stopMicRecording(hint) {
  if (!isRecording) return;
  isRecording = false;
  // 等一小会让最后的音频帧发出
  await new Promise(r => setTimeout(r, 200));

  // 断开音频链
  try {
    if (workletNode) workletNode.disconnect();
    if (mediaStream) mediaStream.getTracks().forEach(t => t.stop());
    if (audioCtx) await audioCtx.close();
  } catch (e) {}
  workletNode = null; mediaStream = null; audioCtx = null;

  resetMicUI();
  cmdInput.placeholder = hint || '正在收尾识别...';

  // 通知后端结束(发末帧)，后端会返回最终结果后发 done
  if (recWs && recWs.readyState === WebSocket.OPEN) {
    recWs.send(JSON.stringify({ type: 'finish' }));
  } else {
    // 连接已断，直接收尾
    finishRecordingUI();
  }
}

micBtn.addEventListener('click', () => {
  if (isBusy) { alert('任务执行中，请等待完成'); return; }

  if (isRecording) {
    stopMicRecording('已结束录音，正在最终识别...');
    return;
  }

  if (!micReady) {
    cmdInput.placeholder = '正在处理中，请稍等再点...';
    return;
  }

  // 开始录音
  baseText = cmdInput.value;
  recordStatus('开始录音识别', 'busy');
  startMicRecording();
});

// ==================== 摄像头实时画面 ====================
const cameraWsUrl = `${wsProtocol}//${location.host}/ws/camera`;
let cameraWs = null;
let cameraReconnectTimer = null;
let cameraStopReconnect = false;
let browserCameraStarted = false;
let browserCameraUploadTimer = null;
let backendCameraSource = 'unknown';
let primaryCameraChannel = null;
let thermalCameraChannel = null;
let thermalWs = null;
let thermalReconnectTimer = null;
let thermalStopReconnect = false;
const thermalFeedImg = document.getElementById('thermalCameraFeedImg');
const thermalPlaceholder = document.getElementById('thermalCameraPlaceholder');
const thermalStatusText = document.getElementById('thermalCameraStatusText');
// 控制区复用首页已收到的画面，不再增加视频连接或重复采集。
const controlPreview = {
  primary: { image: null, text: '等待实时画面', online: false },
  thermal: { image: null, text: '等待红外画面', online: false },
};
const ptzLiveImg = document.getElementById('ptzLiveImg');
const ptzLiveVideo = document.getElementById('ptzLiveVideo');
const ptzLivePlaceholder = document.getElementById('ptzLivePlaceholder');
function renderControlPreview() {
  const thermal = document.getElementById('ptzLens').value === '2';
  const state = controlPreview[thermal ? 'thermal' : 'primary'];
  const stream = !thermal && browserCameraStarted ? cameraFeedVideo?.srcObject : null;
  document.getElementById('ptzLiveTitle').textContent = `实时画面 · ${thermal ? '红外' : '可见光'}`;
  const status = document.getElementById('ptzLiveStatus');
  status.textContent = state.text;
  status.style.color = state.online ? '#b5f5d2' : '#ffd7a8';
  if (stream) {
    if (ptzLiveVideo.srcObject !== stream) {
      ptzLiveVideo.srcObject = stream;
      ptzLiveVideo.play().catch(() => {});
    }
    ptzLiveVideo.style.display = 'block';
    ptzLiveImg.style.display = 'none';
    ptzLivePlaceholder.style.display = 'none';
  } else {
    // 解除引用即可，不停止与首页共享的浏览器相机轨道。
    if (ptzLiveVideo.srcObject) ptzLiveVideo.srcObject = null;
    ptzLiveVideo.style.display = 'none';
    if (state.image) {
      if (ptzLiveImg.getAttribute('src') !== state.image) ptzLiveImg.src = state.image;
      ptzLiveImg.style.display = 'block';
      ptzLivePlaceholder.style.display = 'none';
    } else {
      ptzLiveImg.removeAttribute('src');
      ptzLiveImg.style.display = 'none';
      ptzLivePlaceholder.style.display = 'block';
    }
  }
}
document.getElementById('ptzLens').addEventListener('change', renderControlPreview);
const browserCameraTestBtn = document.getElementById('browserCameraTestBtn');
if (browserCameraTestBtn && !window.inspectionAccess.public_mode &&
    (!window.inspectionAccess.local_auth || window.inspectionAccess.admin_full)) {
  browserCameraTestBtn.hidden = false;
  browserCameraTestBtn.onclick = async () => {
    if (browserCameraStarted) {
      clearInterval(browserCameraUploadTimer);
      browserCameraUploadTimer = null;
      cameraFeedVideo?.srcObject?.getTracks().forEach(track => track.stop());
      if (cameraFeedVideo) { cameraFeedVideo.srcObject = null; cameraFeedVideo.style.display = 'none'; }
      browserCameraStarted = false;
      browserCameraTestBtn.textContent = '启用浏览器测试相机';
      setCameraStatus('已停止测试相机，等待机器人画面');
    } else {
      await startBrowserCameraFallback('手动启用浏览器测试相机');
      if (browserCameraStarted) browserCameraTestBtn.textContent = '停止浏览器测试相机';
    }
  };
}



document.getElementById('captureWaterBtn').addEventListener('click', async event => {
  const button = event.currentTarget;
  button.disabled = true;
  button.textContent = '等待画面稳定并检测…';
  resetWaterDetection();
  document.getElementById('waterTextOutput').textContent = '正在获取检测图片…';
  try {
    await PTZPanel.pauseForDetection();
    const response = await fetch('/api/water/detect?location=T1', { method: 'POST' });
    const payload = await response.json();
    if (!response.ok || !payload.ok) throw new Error(payload.error || '检测请求失败');
    if (payload.water_result_version !== 3) throw new Error('检测后端仍为旧版本，请在启动窗口按 Ctrl+C，再运行 .\\platform 重启，然后刷新网页');
    applyResultPayload({
      task: '积水检测', point: payload.location, is_normal: payload.is_normal,
      status: payload.status || (payload.is_normal ? 'normal' : 'abnormal'),
      conclusion: payload.message, puddle_percent: `${(payload.score * 100).toFixed(2)}%`,
      overlay_url: payload.data.overlay_url,
    });
  } catch (error) {
    applyResultPayload({ task: '积水检测', status: 'error', conclusion: error.message });
  } finally {
    PTZPanel.resumeAfterDetection();
    button.disabled = false;
    button.textContent = '取稳定帧并检测积水';
  }
});

function setCameraStatus(text, ok = false) {
  if (cameraStatusText) {
    cameraStatusText.textContent = text || '等待视频流';
    cameraStatusText.style.color = ok ? '#b5f5d2' : '#ffd7a8';
  }
  controlPreview.primary = {
    text: text || '等待视频流', online: ok,
    image: ok && cameraFeedImg?.style.display === 'block' ? cameraFeedImg.getAttribute('src') : null,
  };
  renderControlPreview();
}

async function uploadBrowserCameraFrame() {
  if (!cameraFeedVideo || cameraFeedVideo.readyState < 2) return;
  const sourceWidth = cameraFeedVideo.videoWidth || 640;
  const sourceHeight = cameraFeedVideo.videoHeight || 480;
  if (!sourceWidth || !sourceHeight) return;

  const canvas = document.createElement('canvas');
  const targetWidth = 640;
  const targetHeight = Math.max(1, Math.round(sourceHeight * targetWidth / sourceWidth));
  canvas.width = targetWidth;
  canvas.height = targetHeight;
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  ctx.drawImage(cameraFeedVideo, 0, 0, targetWidth, targetHeight);

  canvas.toBlob(async (blob) => {
    if (!blob) return;
    try {
      await fetch('/api/camera/upload', {
        method: 'POST',
        headers: { 'Content-Type': 'image/jpeg' },
        body: blob,
      });
    } catch (e) {
      setCameraStatus('视频已显示，快照上传失败');
    }
  }, 'image/jpeg', 0.82);
}

async function startBrowserCameraFallback(reason = '') {
  if (backendCameraSource !== 'usb' || window.inspectionAccess.public_mode) return;
  if (window.inspectionAccess.read_only) {
    setCameraStatus('系统摄像头暂不可用，正在重连');
    return;
  }
  if (browserCameraStarted) return;
  if (!window.isSecureContext) {
    const detail = reason || '系统摄像头暂不可用';
    setCameraStatus('系统摄像头暂不可用，正在重连');
    if (cameraPlaceholder) {
      cameraPlaceholder.style.display = 'block';
      const strong = document.createElement('strong'); strong.textContent = '视频流暂未连接';
      const span = document.createElement('span'); span.textContent = `${detail}；局域网页面将自动重试系统摄像头`;
      cameraPlaceholder.replaceChildren(strong, span);
    }
    return;
  }
  if (!navigator.mediaDevices?.getUserMedia) {
    setCameraStatus('浏览器不支持摄像头');
    if (cameraPlaceholder) {
      cameraPlaceholder.style.display = 'block';
      cameraPlaceholder.innerHTML = '<strong>视频流未连接</strong><span>当前浏览器不支持摄像头调用</span>';
    }
    return;
  }

  browserCameraStarted = true;
  setCameraStatus('等待允许摄像头权限...');
  try {
    const stream = await navigator.mediaDevices.getUserMedia({
      video: { width: { ideal: 1280 }, height: { ideal: 720 } },
      audio: false,
    });
    if (cameraFeedVideo) {
      cameraFeedVideo.srcObject = stream;
      cameraFeedVideo.style.display = 'block';
      await cameraFeedVideo.play();
    }
    if (cameraFeedImg) cameraFeedImg.style.display = 'none';
    if (cameraPlaceholder) cameraPlaceholder.style.display = 'none';
    setCameraStatus('浏览器测试画面（非机器人相机）', true);
    uploadBrowserCameraFrame();
    if (browserCameraUploadTimer) clearInterval(browserCameraUploadTimer);
    browserCameraUploadTimer = setInterval(uploadBrowserCameraFrame, 1000);
  } catch (e) {
    browserCameraStarted = false;
    setCameraStatus('摄像头权限未开启');
    if (cameraPlaceholder) {
      cameraPlaceholder.style.display = 'block';
      const strong = document.createElement('strong'); strong.textContent = '视频流未连接';
      const span = document.createElement('span'); span.textContent = reason || '请在 Chrome 中允许摄像头权限';
      cameraPlaceholder.replaceChildren(strong, span);
    }
  }
}

function readCameraFrames(socket, channel, onMessage) {
  socket.binaryType = 'arraybuffer';
  const local = ['127.0.0.1','localhost','[::1]'].includes(location.hostname);
  let imageUrl = null, started = null, frames = 0, fps = null, frameDelay = null;
  socket.onmessage = async ({ data }) => {
    if (typeof data === 'string') {
      let message;
      try { message = JSON.parse(data); } catch { return; }
      onMessage(message);
      return;
    }
    if (!(data instanceof ArrayBuffer) || data.byteLength <= 8) {
      socket.close(1003);
      return;
    }
    const received = Number(new DataView(data).getBigUint64(0));
    const url = URL.createObjectURL(new Blob([new Uint8Array(data, 8)], {type:'image/jpeg'}));
    try {
      const image = new Image();
      image.src = url;
      await image.decode();
      if (socket.readyState !== WebSocket.OPEN) return;
      const now = performance.now();
      started ??= now;
      if (now - started >= 1000) {
        fps = Math.round(frames * 1000 / (now - started));
        frameDelay = local ? Math.max(0, Date.now() - received) : null;
        started = now;
        frames = 0;
      }
      frames++;
      const old = imageUrl;
      imageUrl = url;
      onMessage({type:'camera_frame', image:url, channel, width:image.naturalWidth, height:image.naturalHeight, fps, frameDelay});
      if (old) URL.revokeObjectURL(old);
      socket.send('{"type":"camera_frame_ready"}');
    } catch {
      socket.close(1003);
    } finally {
      if (imageUrl !== url) URL.revokeObjectURL(url);
    }
  };
  return () => {
    if (imageUrl) URL.revokeObjectURL(imageUrl);
    imageUrl = null;
  };
}

function cameraFrameLabel(frame) {
  const fps = frame.fps == null ? '' : ` · ${frame.fps} FPS`;
  const age = frame.frameDelay == null ? '' : ` · 取帧到解码 ${frame.frameDelay} ms`;
  return `实时 · ${frame.channel || 'USB'} · ${frame.width}×${frame.height}${fps}${age}`;
}

function connectCameraWS() {
  if (cameraReconnectTimer) {
    clearTimeout(cameraReconnectTimer);
    cameraReconnectTimer = null;
  }
  try {
    cameraWs = new WebSocket(cameraWsUrl + (backendCameraSource === 'rtsp' ? '?format=jpeg' : ''));
  } catch (e) {
    setCameraStatus('摄像头连接失败');
    return;
  }

  const current = cameraWs;
  current.onopen = () => {
    setCameraStatus('正在连接摄像头...', true);
  };

  current.onclose = () => {
    releaseFrames();
    if (cameraWs !== current) return;
    if (!browserCameraStarted) {
      cameraFeedImg.style.display = 'none';
      cameraFeedImg.removeAttribute('src');
      cameraPlaceholder.style.display = 'block';
    }
    setCameraStatus('摄像头断开，稍后重连');
    if (!cameraStopReconnect) {
      cameraReconnectTimer = setTimeout(connectCameraWS, 3000);
    }
  };

  current.onerror = () => {
    setCameraStatus('摄像头连接异常');
    try { current.close(); } catch (e) {}
  };

  const releaseFrames = readCameraFrames(current, primaryCameraChannel, msg => {
    if (msg.type === 'camera_status') {
      setCameraStatus(msg.message || '摄像头已连接', msg.status === 'online');
    } else if (msg.type === 'camera_frame') {
      if (cameraFeedImg) {
        cameraFeedImg.src = msg.image;
        cameraFeedImg.style.display = 'block';
      }
      if (cameraFeedVideo) cameraFeedVideo.style.display = 'none';
      if (cameraPlaceholder) cameraPlaceholder.style.display = 'none';
      setCameraStatus(cameraFrameLabel(msg), true);
    } else if (msg.type === 'camera_error') {
      cameraStopReconnect = false;
      setCameraStatus(msg.message || '摄像头不可用');
      if (cameraFeedImg) cameraFeedImg.style.display = 'none';
      cameraPlaceholder.style.display = 'block';

    }
  });
}

// 红外有独立连接、重连计时器和显示区，断流时不影响主通道检测。
function setThermalStatus(text, online = false) {
  thermalStatusText.textContent = text;
  thermalStatusText.style.color = online ? '#b5f5d2' : '#ffd7a8';
  controlPreview.thermal = {
    text, online,
    image: online && thermalFeedImg.style.display === 'block' ? thermalFeedImg.getAttribute('src') : null,
  };
  renderControlPreview();
}

function clearThermalPreview() {
  thermalFeedImg.style.display = 'none';
  thermalFeedImg.removeAttribute('src');
  thermalPlaceholder.style.display = 'block';
}

function connectThermalWS() {
  if (thermalStopReconnect) return;
  clearTimeout(thermalReconnectTimer);
  thermalReconnectTimer = null;
  setThermalStatus('正在连接红外通道…');
  try {
    thermalWs = new WebSocket(`${cameraWsUrl}?stream=thermal&format=jpeg`);
  } catch (error) {
    clearThermalPreview();
    setThermalStatus('红外连接失败，稍后重连');
    thermalReconnectTimer = setTimeout(connectThermalWS, 3000);
    return;
  }
  const current = thermalWs;
  let failureMessage = '';
  const releaseFrames = readCameraFrames(current, thermalCameraChannel, message => {
    if (message.type === 'camera_frame') {
      thermalFeedImg.src = message.image;
      thermalFeedImg.style.display = 'block';
      thermalPlaceholder.style.display = 'none';
      setThermalStatus(cameraFrameLabel(message), true);
    } else if (message.type === 'camera_error') {
      failureMessage = message.message || '红外视频流不可用';
      clearThermalPreview();
      setThermalStatus(failureMessage);
    }
  });
  current.onerror = () => current.close();
  current.onclose = () => {
    releaseFrames();
    if (thermalWs !== current) return;
    clearThermalPreview();
    setThermalStatus(failureMessage || '红外断开，稍后重连');
    if (!thermalStopReconnect) thermalReconnectTimer = setTimeout(connectThermalWS, 3000);
  };
}

window.addEventListener('beforeunload', () => {
  cameraStopReconnect = true;
  thermalStopReconnect = true;
  clearTimeout(cameraReconnectTimer);
  clearTimeout(thermalReconnectTimer);
  if (cameraWs) cameraWs.close();
  if (thermalWs) thermalWs.close();
});

window.inspectionSessionReady.then(() => fetch('/api/camera/config'))
  .then(response => {
    if (!response.ok) throw new Error('摄像头配置读取失败');
    return response.json();
  })
  .then(config => {
    backendCameraSource = config.source;
    if (browserCameraTestBtn) browserCameraTestBtn.hidden = config.source !== 'usb' || window.inspectionAccess.public_mode || (window.inspectionAccess.local_auth && !window.inspectionAccess.admin_full);
    primaryCameraChannel = config.channel;
    document.getElementById('primaryCameraLabel').textContent =
      config.source === 'usb' ? '本机摄像头' : `双光谱云台 · ${config.channel === '201' ? '红外主通道' : '可见光'}`;
    document.getElementById('captureWaterBtn').title = `仅使用主通道 ${primaryCameraChannel || 'USB'} 选取稳定帧检测`;
    const access = window.inspectionAccess;
    const canView = !access.local_auth || access.admin_full;
    const canDetect = !access.read_only;
    document.getElementById('captureWaterBtn').disabled = !canDetect;
    if (!canView) {
      setCameraStatus('当前账号未开放相机');
      setThermalStatus('当前账号未开放相机');
      return;
    }
    connectCameraWS();
    if (config.streams?.thermal?.enabled) {
      thermalCameraChannel = config.streams.thermal.channel;
      connectThermalWS();
    } else {
      setThermalStatus('独立红外通道未启用');
    }
  })
  .catch(() => {
    setCameraStatus('摄像头配置读取失败，请刷新重试');
    setThermalStatus('摄像头配置读取失败，请刷新重试');
  });

// ==================== 云台方向与镜头控制 ====================
const PTZPanel = (() => {
  const lens = document.getElementById('ptzLens');
  const speed = document.getElementById('ptzSpeed');
  const stopButton = document.getElementById('ptzStopBtn');
  const message = document.getElementById('ptzMessage');
  const moveButtons = [...document.querySelectorAll('[data-ptz-action]')];
  let channels = [];
  let ready = false;
  let active = null;
  let pending = false;
  let stopping = false;
  let detecting = false;
  let timer = null;
  let generation = 0;

  function showMessage(text, error = false) {
    message.textContent = text;
    message.classList.toggle('error', error);
  }

  function refreshButtons() {
    renderControlPreview();
    const capability = channels.find(channel => channel.id === Number(lens.value));
    moveButtons.forEach(button => {
      const action = button.dataset.ptzAction;
      const supported = capability && (action.startsWith('zoom_') ? capability.zoom :
        (!/left|right/.test(action) || capability.pan) && (!/up|down/.test(action) || capability.tilt));
      button.disabled = !ready || detecting || !supported;
    });
    lens.disabled = !ready || detecting || !!active || pending || stopping;
    speed.disabled = !ready || detecting || !!active || pending || stopping;
    stopButton.disabled = !ready;
  }

  async function command(action, channel) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch('/api/camera/ptz', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ action, channel, speed: Number(speed.value) }), signal: controller.signal,
      });
      const data = await response.json();
      if (!response.ok || !data.ok) throw new Error(data.error || '云台控制请求失败');
      return data;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('控制请求超时，请检查网络并点击停止');
      throw error;
    } finally {
      clearTimeout(timeout);
    }
  }

  async function stop(force = false) {
    const hadMotion = !!active || pending;
    const channel = active?.channel || Number(lens.value);
    const token = ++generation;
    active = null;
    clearTimeout(timer);
    moveButtons.forEach(button => button.classList.remove('is-held'));
    if ((!hadMotion && !force) || !ready) { refreshButtons(); return; }
    stopping = true;
    refreshButtons();
    try {
      await command('stop', channel);
      if (token === generation) showMessage('已停止，可调整视角或取稳定帧检测');
    } catch (error) {
      if (token === generation) showMessage(error.message, true);
      throw error;
    } finally {
      stopping = false;
      refreshButtons();
    }
  }

  function start(button, once = false) {
    if (button.disabled || active || pending || stopping || detecting) return;
    const token = ++generation;
    active = { action: button.dataset.ptzAction, channel: Number(lens.value), token };
    button.classList.add('is-held');
    refreshButtons();
    showMessage(once ? '正在微调视角…' : '正在调整，松开即可停止');
    const current = active;
    async function pulse() {
      if (active?.token !== token) return;
      pending = true;
      try {
        await command(current.action, current.channel);
        if (active?.token === token) {
          if (once) {
            active = null;
            button.classList.remove('is-held');
            showMessage('视角已微调');
          } else timer = setTimeout(pulse, 60);
        }
      } catch (error) {
        if (active?.token === token) {
          active = null;
          button.classList.remove('is-held');
          showMessage(error.message, true);
        }
      } finally {
        pending = false;
        refreshButtons();
      }
    }
    pulse();
  }

  moveButtons.forEach(button => {
    button.addEventListener('pointerdown', event => {
      if (event.button !== 0 || button.disabled) return;
      event.preventDefault();
      button.setPointerCapture(event.pointerId);
      start(button);
    });
    // 键盘 Enter/Space 的原生 click 无 pointerdown，执行一次有界微调。
    button.addEventListener('click', event => { if (event.detail === 0) start(button, true); });
    button.addEventListener('lostpointercapture', () => { if (active) stop().catch(() => {}); });
  });
  window.addEventListener('pointerup', () => { if (active) stop().catch(() => {}); });
  window.addEventListener('pointercancel', () => { if (active) stop().catch(() => {}); });
  window.addEventListener('blur', () => { if (active) stop().catch(() => {}); });
  window.addEventListener('beforeunload', () => { if (active || pending) stop().catch(() => {}); });
  document.addEventListener('visibilitychange', () => { if (document.hidden && active) stop().catch(() => {}); });
  stopButton.addEventListener('click', () => stop(true).catch(() => {}));
  lens.addEventListener('change', refreshButtons);
  speed.addEventListener('input', () => { document.getElementById('ptzSpeedValue').textContent = speed.value; });

  async function connect() {
    const reconnect = document.getElementById('ptzReconnectBtn');
    reconnect.disabled = true;
    try {
      await stop();
      ready = false;
      refreshButtons();
      showMessage('正在连接云台控制…');
      const response = await fetch('/api/camera/ptz');
      const data = await response.json();
      if (!response.ok || !data.enabled) throw new Error(data.error || data.message || '云台控制不可用');
      channels = data.channels.filter(channel => channel.enabled);
      lens.replaceChildren(...channels.map(channel => new Option(`${channel.label}镜头`, channel.id)));
      ready = channels.length > 0;
      showMessage(data.message);
    } catch (error) {
      ready = false;
      showMessage(error.message, true);
    } finally {
      reconnect.disabled = false;
      refreshButtons();
    }
  }
  document.getElementById('ptzReconnectBtn').addEventListener('click', connect);
  window.inspectionSessionReady.then(connect);
  window.addEventListener('inspection:pagechange', () => { if (active || pending) stop().catch(() => {}); });
  return {
    async pauseForDetection() {
      detecting = true;
      refreshButtons();
      await stop();
    },
    resumeAfterDetection() { detecting = false; refreshButtons(); },
  };
})();

// ==================== 真实地图与实时定位 ====================
const robotPoseTimeoutMs = 5000;

function navigationMapId(floor) {
  return floor?.navigationMapId ?? floor?.mapId;
}

function robotMapIssue(pose, floor) {
  if (!floor) return '尚未选择地图';
  if (floor.localOnly) return '仅限本地打点，尚未关联真机地图';
  if (!pose || pose.motionState === -1) return '未收到实时定位，请检查机器狗连接';
  if (pose.mapId != null && String(pose.mapId) !== String(navigationMapId(floor))) {
    return '机器狗上报的地图编号与所选地图不一致';
  }
  // 不同建图目录可能共用同一设备编号。现场提供栅格时必须同时核对。
  const grid = pose.grid;
  if (grid) {
    const matches = (a, b) => Number.isFinite(a) && Number.isFinite(b) && Math.abs(a - b) <= 1e-5;
    if (!matches(grid.resolution, floor.resolution) || !matches(grid.height, floor.height)
        || !matches(grid.origin?.[0], floor.origin[0]) || !matches(grid.origin?.[1], floor.origin[1])) {
      return '机器狗当前栅格与所选地图不匹配，请核对真机加载的地图';
    }
  } else if (floor.requireGrid) {
    return '未收到完整的实时栅格参数，暂不能核对真机地图';
  } else if (pose.mapId == null && pose.valid && !(pose.posZ >= floor.zMin && pose.posZ <= floor.zMax)) {
    return '机器狗定位高度与所选楼层不匹配';
  }
  return '';
}

function pointInsideFloor(point, floor) {
  const u = (point.posX - floor.origin[0]) / floor.resolution;
  const v = (point.posY - floor.origin[1]) / floor.resolution;
  return Number.isFinite(point.posX) && Number.isFinite(point.posY)
    && u >= 0 && v >= 0 && u < floor.width && v < floor.height;
}

function robotPoseIsOnFloor(pose, floor) {
  return Boolean(pose?.valid && Number.isFinite(pose.posZ) && !robotMapIssue(pose, floor)
    && pointInsideFloor(pose, floor));
}

const MapView = (() => {
  const surface = document.getElementById('mapSurface');
  const mapCanvas = document.getElementById('mapCanvas');
  const overlay = document.getElementById('robotOverlay');
  const floorSelect = document.getElementById('floorSelect');
  const robotToggle = document.getElementById('robotToggle');
  const robotStatus = document.getElementById('robotStatus');
  if (!surface || !mapCanvas || !overlay) return null;

  const mapCtx = mapCanvas.getContext('2d');
  const overlayCtx = overlay.getContext('2d');
  let floors = [];
  let currentFloor = null;
  let mapImage = null;
  let mapLoadId = 0;
  let scale = 1;
  let offsetX = 0;
  let offsetY = 0;
  let viewMode = 15;
  let robotWs = null;
  let robotPose = null;
  let poseReceivedAt = -Infinity;
  let poseTimer;
  const poseSubscribers = new Set();
  let trail = [];
  let dragging = false;
  let dragStart = null;
  const trailStoreKey = 'myapp_robot_trail';
  const maxTrailMeters = 20;

  function setRobotStatus(text, state = 'muted') {
    if (!robotStatus) return;
    robotStatus.textContent = text;
    robotStatus.style.color = state === 'ok' ? '#37f0b2' : state === 'error' ? '#ff6f91' : state === 'busy' ? '#ffd166' : '#83bde8';
  }

  function resizeCanvas() {
    const rect = surface.getBoundingClientRect();
    if (rect.width < 1 || rect.height < 1) return;
    [mapCanvas, overlay].forEach(canvas => {
      canvas.width = Math.floor(rect.width);
      canvas.height = Math.floor(rect.height);
    });
    resetMapView();
  }

  function mapToImage(x, y) {
    if (!currentFloor) return { u: 0, v: 0 };
    const resolution = Number(currentFloor.resolution) || 1;
    const origin = currentFloor.origin || [0, 0, 0];
    const u = (x - origin[0]) / resolution - 0.5;
    const v = currentFloor.height - ((y - origin[1]) / resolution) - 0.5;
    return { u, v };
  }

  function imageToScreen(u, v) {
    return { x: u * scale + offsetX, y: v * scale + offsetY };
  }

  function resetMapView() {
    if (viewMode === 0 || !robotPoseIsOnFloor(robotPose, currentFloor)) fitMap();
    else followRobot();
  }

  function fitMap() {
    if (!mapImage || !currentFloor) {
      render();
      return;
    }
    const width = mapCanvas.width;
    const height = mapCanvas.height;
    scale = Math.min(width / currentFloor.width, height / currentFloor.height) * 0.96;
    offsetX = (width - currentFloor.width * scale) / 2;
    offsetY = (height - currentFloor.height * scale) / 2;
    render();
  }

  function followRobot() {
    if (viewMode === 0 || !mapImage || !robotPoseIsOnFloor(robotPose, currentFloor)) {
      render();
      return;
    }
    const spanPx = viewMode / currentFloor.resolution;
    scale = Math.min(mapCanvas.width, mapCanvas.height) / spanPx;
    const img = mapToImage(robotPose.posX, robotPose.posY);
    offsetX = mapCanvas.width / 2 - img.u * scale;
    offsetY = mapCanvas.height / 2 - img.v * scale;
    render();
  }

  function render() {
    mapCtx.clearRect(0, 0, mapCanvas.width, mapCanvas.height);
    mapCtx.fillStyle = '#061f42';
    mapCtx.fillRect(0, 0, mapCanvas.width, mapCanvas.height);
    if (!mapImage || !currentFloor) {
      mapCtx.fillStyle = '#9ccfff';
      mapCtx.font = '12px Microsoft YaHei, sans-serif';
      mapCtx.fillText('等待地图资源...', 14, 24);
      overlayCtx.clearRect(0, 0, overlay.width, overlay.height);
      return;
    }
    mapCtx.save();
    mapCtx.translate(offsetX, offsetY);
    mapCtx.scale(scale, scale);
    mapCtx.imageSmoothingEnabled = scale < 4;
    mapCtx.drawImage(mapImage, 0, 0);
    mapCtx.strokeStyle = '#21c9ff';
    mapCtx.lineWidth = 2 / Math.max(scale, 0.01);
    mapCtx.strokeRect(0, 0, currentFloor.width, currentFloor.height);
    mapCtx.restore();
    drawRobot();
  }

  function drawRobot() {
    overlayCtx.clearRect(0, 0, overlay.width, overlay.height);
    if (!mapImage || !robotPoseIsOnFloor(robotPose, currentFloor)) return;
    if (trail.length >= 2) {
      overlayCtx.strokeStyle = 'rgba(148,163,184,.58)';
      overlayCtx.lineWidth = 2;
      overlayCtx.setLineDash([6, 5]);
      overlayCtx.beginPath();
      trail.forEach((point, index) => {
        const img = mapToImage(point.posX, point.posY);
        const screen = imageToScreen(img.u, img.v);
        if (index === 0) overlayCtx.moveTo(screen.x, screen.y);
        else overlayCtx.lineTo(screen.x, screen.y);
      });
      overlayCtx.stroke();
      overlayCtx.setLineDash([]);
    }
    const img = mapToImage(robotPose.posX, robotPose.posY);
    const screen = imageToScreen(img.u, img.v);
    const yaw = Number(robotPose.yawRad) || 0;
    const size = 14;
    const cos = Math.cos(yaw);
    const sin = -Math.sin(yaw);
    const glow = overlayCtx.createRadialGradient(screen.x, screen.y, 2, screen.x, screen.y, size * 1.8);
    glow.addColorStop(0, 'rgba(55,240,178,.34)');
    glow.addColorStop(1, 'rgba(55,240,178,0)');
    overlayCtx.fillStyle = glow;
    overlayCtx.beginPath();
    overlayCtx.arc(screen.x, screen.y, size * 1.8, 0, Math.PI * 2);
    overlayCtx.fill();

    overlayCtx.fillStyle = '#37f0b2';
    overlayCtx.strokeStyle = '#ffffff';
    overlayCtx.lineWidth = 2;
    overlayCtx.beginPath();
    overlayCtx.moveTo(screen.x + cos * size, screen.y + sin * size);
    overlayCtx.lineTo(screen.x + Math.cos(yaw + 2.55) * size * .78, screen.y - Math.sin(yaw + 2.55) * size * .78);
    overlayCtx.lineTo(screen.x - cos * size * .25, screen.y - sin * size * .25);
    overlayCtx.lineTo(screen.x + Math.cos(yaw - 2.55) * size * .78, screen.y - Math.sin(yaw - 2.55) * size * .78);
    overlayCtx.closePath();
    overlayCtx.fill();
    overlayCtx.stroke();
  }

  function saveTrail() {
    try { localStorage.setItem(trailStoreKey, JSON.stringify(trail)); } catch (e) {}
  }

  function loadTrail() {
    try { trail = JSON.parse(localStorage.getItem(trailStoreKey) || '[]') || []; } catch (e) { trail = []; }
  }

  function trimTrail() {
    let length = 0;
    let startIndex = 0;
    for (let i = trail.length - 1; i > 0; i -= 1) {
      length += Math.hypot(trail[i].posX - trail[i - 1].posX, trail[i].posY - trail[i - 1].posY);
      if (length > maxTrailMeters) {
        startIndex = i;
        break;
      }
    }
    if (startIndex > 0) trail = trail.slice(startIndex);
  }

  function updateDogPanel(pose) {
    const battery = document.getElementById('dogBattery');
    const motion = document.getElementById('dogMotion');
    const location = document.getElementById('dogLocation');
    const coord = document.getElementById('dogCoord');
    if (battery) battery.textContent = pose?.electricity >= 0 ? `${pose.electricity}%` : '--';
    if (motion) motion.textContent = robotMotionLabel(pose?.motionState);
    const live = document.getElementById('teleopLive');
    if (live) {
      const state = pose?.motionState;
      const speed = Number.isFinite(pose?.speed) ? ` · 速度 ${pose.speed.toFixed(2)} 米/秒` : '';
      const hint = state === 4 || state === 16 ? '按住方向键移动' :
        state === 2 || state === 3 ? '站立时方向键无效' :
        state === 0 ? '趴下时方向键无效' : state === 6 ? '请现场核对急停及机身状态' : '';
      live.textContent = `真机 · ${robotMotionLabel(state)}${speed}${hint ? ' · ' + hint : ''}`;
    }
    if (location) location.textContent = pose?.valid ? '有上报' : pose?.motionState >= 0 ? '丢失' : '离线';
    if (coord) coord.textContent = pose?.valid ? `${pose.posX.toFixed(1)}, ${pose.posY.toFixed(1)}` : '无定位';
  }

  function onPose(pose) {
    const wasOnFloor = robotPoseIsOnFloor(robotPose, currentFloor);
    clearTimeout(poseTimer);
    robotPose = pose;
    poseReceivedAt = pose ? performance.now() : -Infinity;
    if (pose) poseTimer = setTimeout(() => onPose(null), robotPoseTimeoutMs);
    for (const notify of poseSubscribers) notify(pose, poseReceivedAt);
    updateDogPanel(pose);
    if (!pose?.valid) {
      setRobotStatus(pose?.motionState >= 0 ? '定位丢失' : '离线', 'error');
      drawRobot();
      return;
    }
    const floor = floors.find(item => robotPoseIsOnFloor(pose, item));
    const label = floor ? (pose.mapId == null && !pose.grid ? `推测${floor.displayName}` : floor.displayName)
      : pose.mapId != null ? `未知地图 ${pose.mapId}` : '楼层未知';
    setRobotStatus(`${label} ${pose.posX.toFixed(1)},${pose.posY.toFixed(1)}`, 'ok');
    const last = trail[trail.length - 1];
    const point = { floorId: floor?.floorId, mapId: floor?.mapId, posX: pose.posX, posY: pose.posY };
    if (!floor) {
      trail = [];
    } else if (!last || last.floorId !== point.floorId || last.mapId !== point.mapId
               || Math.hypot(pose.posX - last.posX, pose.posY - last.posY) > 2) {
      trail = [point];
    } else if (Math.hypot(pose.posX - last.posX, pose.posY - last.posY) > 0.05) {
      trail.push(point);
      trimTrail();
    }
    saveTrail();
    if (viewMode === 0) render();
    else if (wasOnFloor && floor !== currentFloor) fitMap();
    else followRobot();
  }

  async function loadFloor(floorId) {
    const floor = floors.find(item => item.floorId === floorId);
    if (!floor) return;
    const loadId = ++mapLoadId;
    currentFloor = floor;
    mapImage = null;
    render();
    const img = new Image();
    img.onload = () => {
      if (loadId !== mapLoadId) return;
      mapImage = img;
      resetMapView();
    };
    img.onerror = () => {
      if (loadId === mapLoadId) setRobotStatus('地图加载失败', 'error');
    };
    img.src = `${floor.image}?t=${Date.now()}`;
  }

  async function loadFloors() {
    try {
      const response = await fetch('/api/map/floors');
      const data = await response.json();
      floors = data.floors || [];
      if (!floors.length) {
        setRobotStatus('无地图', 'error');
        render();
        return;
      }
      const initial = floors.find(floor => floor.floorId === data.defaultFloorId) || floors[0];
      if (floorSelect) {
        floorSelect.replaceChildren(...floors.map(floor => new Option(floor.displayName, floor.floorId)));
        floorSelect.value = initial.floorId;
        floorSelect.addEventListener('change', event => loadFloor(event.target.value));
      }
      await loadFloor(initial.floorId);
      setRobotStatus('地图就绪');
    } catch (e) {
      setRobotStatus('地图接口异常', 'error');
      render();
    }
  }

  function setViewMode(mode) {
    viewMode = mode;
    document.querySelectorAll('#page-overview [data-view]').forEach(button => {
      const active = Number(button.dataset.view) === mode;
      button.classList.toggle('active', active);
    });
    resetMapView();
  }

  function toggleRobot(on) {
    if (!on) {
      const previous = robotWs;
      robotWs = null;
      previous?.close();
      onPose(null);
      setRobotStatus('未连接');
      return;
    }
    if (robotWs) return;
    setRobotStatus('连接中...', 'busy');
    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const socket = new WebSocket(`${proto}//${location.host}/ws/robot`);
    robotWs = socket;
    socket.onmessage = event => {
      if (socket !== robotWs) return;
      let pose;
      try { pose = JSON.parse(event.data); } catch (e) { pose = null; }
      onPose(pose);
    };
    socket.onerror = () => {
      if (socket === robotWs) setRobotStatus('连接错误', 'error');
    };
    socket.onclose = () => {
      if (socket !== robotWs) return;
      robotWs = null;
      onPose(null);
      setRobotStatus('连接断开', 'error');
    };
  }

  surface.addEventListener('mousedown', event => {
    if (event.button !== 0) return;
    dragging = true;
    dragStart = { x: event.clientX, y: event.clientY };
    surface.style.cursor = 'grabbing';
  });
  window.addEventListener('mousemove', event => {
    if (!dragging || !dragStart) return;
    offsetX += event.clientX - dragStart.x;
    offsetY += event.clientY - dragStart.y;
    dragStart = { x: event.clientX, y: event.clientY };
    render();
  });
  window.addEventListener('mouseup', () => {
    dragging = false;
    dragStart = null;
    surface.style.cursor = 'grab';
  });
  surface.addEventListener('wheel', event => {
    event.preventDefault();
    const rect = surface.getBoundingClientRect();
    const mouseX = event.clientX - rect.left;
    const mouseY = event.clientY - rect.top;
    const factor = event.deltaY < 0 ? 1.15 : 0.87;
    const nextScale = Math.max(0.05, Math.min(24, scale * factor));
    offsetX = mouseX - (mouseX - offsetX) * (nextScale / scale);
    offsetY = mouseY - (mouseY - offsetY) * (nextScale / scale);
    scale = nextScale;
    render();
  }, { passive: false });

  robotToggle?.addEventListener('change', event => toggleRobot(event.target.checked));
  document.querySelectorAll('#page-overview [data-view]').forEach(button => {
    button.addEventListener('click', () => setViewMode(Number(button.dataset.view)));
  });
  window.addEventListener('resize', resizeCanvas);

  loadTrail();
  setTimeout(() => {
    resizeCanvas();
    loadFloors();
    // 默认启动实时定位：勾选开关并建立 /ws/robot 连接
    if (robotToggle && !robotToggle.checked && (!window.inspectionAccess.local_auth || window.inspectionAccess.admin_full)) {
      robotToggle.checked = true;
      toggleRobot(true);
    }
  }, 100);

  function subscribePose(notify) {
    poseSubscribers.add(notify);
    if (robotPose && performance.now() - poseReceivedAt < robotPoseTimeoutMs) {
      notify(robotPose, poseReceivedAt);
    }
    toggleRobot(true);
    return () => {
      poseSubscribers.delete(notify);
      if (!poseSubscribers.size && !robotToggle?.checked) toggleRobot(false);
    };
  }

  function reconnectPose() {
    if (poseSubscribers.size && !robotWs) toggleRobot(true);
  }
  return { resizeCanvas, fitMap, subscribePose, reconnectPose };
})();

// ==================== 取点地图（与总览共用实时定位）====================
const MapPicker = (() => {
  const openBtn = document.getElementById('openMapPickerBtn');
  const modal = document.getElementById('pickerModal');
  const canvasWrap = document.getElementById('pickerCanvasWrap');
  const canvas = document.getElementById('pickerCanvas');
  const floorSelectEl = document.getElementById('pickerFloorSelect');
  const mainFloorSelect = document.getElementById('floorSelect');
  const savedPointsSelect = document.getElementById('pickerSavedPoints');
  const savePointBtn = document.getElementById('savePickerPointBtn');
  const deletePointBtn = document.getElementById('deletePickerPointBtn');
  const poseBtn = document.getElementById('pickerPoseBtn');
  const headerMapId = document.getElementById('pickerHeaderMapId');
  const robotMapLabel = document.getElementById('pickerRobotMap');
  const poseNote = document.getElementById('pickerPoseNote');
  const selectionTitle = document.getElementById('pickerSelectionTitle');
  const statusEl = document.getElementById('pickerStatus');
  const closeBtn = document.getElementById('closePickerBtn');
  const cancelBtn = document.getElementById('cancelPickerBtn');
  const browseBtn = document.getElementById('pickerBrowseBtn');
  const pickBtn = document.getElementById('pickerPickBtn');
  const fitBtn = document.getElementById('fitPickerBtn');
  const clearBtn = document.getElementById('clearPickerBtn');
  const confirmTargetBtn = document.getElementById('confirmPickerTargetBtn');
  const clearTargetBtn = document.getElementById('clearNavTargetBtn');
  const initPoseBtn = document.getElementById('initPoseBtn');
  const sendNavBtn = document.getElementById('sendNavTargetBtn');
  const navigateSavedBtn = document.getElementById('navigateSavedBtn');
  const checkNavBtn = document.getElementById('checkNavBtn');
  const routeUI = {
    pointsTab: document.getElementById('pickerPointsTab'),
    routesTab: document.getElementById('pickerRoutesTab'),
    pointsPanel: document.getElementById('pickerPointsPanel'),
    panel: document.getElementById('pickerRoutesPanel'),
    select: document.getElementById('pickerRouteSelect'),
    name: document.getElementById('pickerRouteName'),
    point: document.getElementById('routePointSelect'),
    steps: document.getElementById('routeSteps'),
    label: document.getElementById('routeStepsLabel'),
    create: document.getElementById('newRouteBtn'),
    add: document.getElementById('addRoutePointBtn'),
    up: document.getElementById('routeUpBtn'),
    down: document.getElementById('routeDownBtn'),
    remove: document.getElementById('removeRoutePointBtn'),
    save: document.getElementById('saveRouteBtn'),
    revert: document.getElementById('revertRouteBtn'),
    delete: document.getElementById('deleteRouteBtn'),
    legend: document.getElementById('routeLegend'),
    status: document.getElementById('pickerRouteStatus'),
    hint: document.getElementById('pickerRouteHint'),
  };
  const cancelNavigationBtn = document.getElementById('cancelNavigationBtn');
  const navHint = document.getElementById('pickerNavHint');
  const pointClearance = document.getElementById('pickerPointClearance');
  const routeClearance = document.getElementById('pickerRouteClearance');
  const clearanceLegend = document.getElementById('clearanceLegend');
  const navProgress = document.getElementById('pickerNavProgress');
  const navNotice = document.getElementById('pickerNavNotice');
  const defaultNavNotice = navNotice.textContent;
  const resultEls = {
    floorId: document.getElementById('pickerResultFloorId'),
    mapId: document.getElementById('pickerResultMapId'),
    frameId: document.getElementById('pickerResultFrameId'),
    posX: document.getElementById('pickerResultPosX'),
    posY: document.getElementById('pickerResultPosY'),
    posZ: document.getElementById('pickerResultPosZ'),
    yawRad: document.getElementById('pickerResultYawRad'),
    yawDeg: document.getElementById('pickerResultYawDeg'),
    zSource: document.getElementById('pickerResultZSource'),
    areaType: document.getElementById('pickerResultAreaType'),
    ready: document.getElementById('pickerResultReady'),
  };
  if (!openBtn || !modal || !canvas || !canvasWrap) return null;

  const ctx = canvas.getContext('2d');
  let floors = [];
  let floorsLoaded = false;
  let defaultFloorId = null;
  let pickerFloor = null;
  let pickerMapImage = null;
  let pickerLoadId = 0;
  let waypoints = [];
  let minClearanceM = null;
  let warningClearanceM = null;
  let waypointRequest = null;
  let activeAction = null;
  let navCheckRequired = false;
  let checkingNav = false;
  let perceptionIssue = '';
  let routeMode = false;
  let routes = [];
  let routeLoadError = '';
  let selectedRouteId = null;
  let draftIds = [];
  let pickerScale = 1;
  let pickerOffsetX = 0;
  let pickerOffsetY = 0;
  let pickerTarget = null;
  let selectedNavTarget = null;
  let pickerMode = 'browse';
  let pickerDragging = false;
  let pickerDragStart = null;
  let pickerPickingYaw = false;
  let pickerPickStart = null;
  let pickerPickEnd = null;
  let pickerPickStartScreen = null;
  let robotPose = null;
  let unsubscribePose = null;
  let poseReceivedAt = -Infinity;

  // ---------- 坐标换算（与系统B逐行一致） ----------
  function floorMapToImage(floor, x, y) {
    if (!floor) return null;
    const resolution = Number(floor.resolution) || 1;
    const origin = floor.origin || [0, 0, 0];
    const posX = Number(x);
    const posY = Number(y);
    if (!Number.isFinite(posX) || !Number.isFinite(posY)) return null;
    return {
      u: (posX - Number(origin[0] || 0)) / resolution,
      v: floor.height - ((posY - Number(origin[1] || 0)) / resolution),
    };
  }

  function floorImageToMap(floor, u, v) {
    if (!floor) return null;
    const resolution = Number(floor.resolution) || 1;
    const origin = floor.origin || [0, 0, 0];
    const originZ = Number(origin[2]);
    const hasOriginZ = !floor.requireGrid && Number.isFinite(originZ) && originZ >= floor.zMin && originZ <= floor.zMax;
    return {
      mapId: floor.mapId ?? floor.floorId ?? '--',
      floorId: floor.floorId,
      floorName: floor.displayName || floor.floorId || '--',
      frameId: 'map',
      posX: Number(origin[0] || 0) + u * resolution,
      posY: Number(origin[1] || 0) + (floor.height - v) * resolution,
      posZ: hasOriginZ ? originZ : null,
      angleYaw: 0,
      yawDeg: 0,
      zSource: hasOriginZ ? '地图原点' : '待填写',
      areaType: '未检测',
      readyState: '已生成，可开始导航',
      navModeLabel: '自主导航',
      speedLabel: '低速',
      obsModeLabel: '开启',
      imageX: u,
      imageY: v,
    };
  }

  function navigateYawNormalize(yaw) {
    let value = (Number(yaw) || 0) % (Math.PI * 2);
    if (value > Math.PI) value -= Math.PI * 2;
    if (value < -Math.PI) value += Math.PI * 2;
    return value;
  }

  function fmtTargetNumber(value) {
    return Number.isFinite(Number(value)) ? Number(value).toFixed(3) : '--';
  }

  function fmtPickerNumber(value) {
    return Number.isFinite(Number(value)) ? Number(value).toFixed(6) : '--';
  }

  function buildPickerTargetFromImages(start, end, readyState = '已生成，可开始导航') {
    if (!start || !end || !pickerFloor) return null;
    const startMap = pickerImageToMap(start.u, start.v);
    const endMap = pickerImageToMap(end.u, end.v);
    if (!startMap || !endMap) return null;
    const angleYaw = navigateYawNormalize(Math.atan2(endMap.posY - startMap.posY, endMap.posX - startMap.posX));
    return {
      ...startMap,
      angleYaw,
      yawDeg: angleYaw * 180 / Math.PI,
      imageX: start.u,
      imageY: start.v,
      directionImageX: end.u,
      directionImageY: end.v,
      readyState,
    };
  }

  function targetSummary(target) {
    if (!target) return '';
    return `X ${fmtTargetNumber(target.posX)}，Y ${fmtTargetNumber(target.posY)}，Z ${fmtTargetNumber(target.posZ)} 米，朝向 ${fmtTargetNumber(target.angleYaw)} rad`;
  }

  // ---------- 状态显示 ----------
  // 系统B 把取点/开机定位/导航结果写进页面“运行事件”流；系统A 的同名函数是整块替换该区域内容的，
  // 直接调用会覆盖系统A当前任务的实时显示，因此这里改为写在取点面板自己的“操作状态”行。
  function setPickerStatus(text, state = '') {
    const status = routeMode ? routeUI.status : statusEl;
    status.textContent = text || '';
    status.style.color = state === 'error' ? '#ffb3b3' : state === 'ok' ? '#9df0bf' : state === 'busy' ? '#ffd166' : '#e6f7ff';
  }

  // ---------- 结果面板 ----------
  function heightEdited() {
    return Boolean(pickerTarget?.id && waypoints.find(p => p.id === pickerTarget.id)?.posZ !== pickerTarget.posZ);
  }

  function liveIssue(initializing = false) {
    const issue = robotMapIssue(robotPose, pickerFloor);
    if (issue) return issue;
    if (performance.now() - poseReceivedAt >= robotPoseTimeoutMs) return '实时定位已过期，请等待更新';
    if (!Number.isInteger(navigationMapId(pickerFloor))) return '未配置有效的设备地图编号';
    if (initializing) return '';
    if (!robotPose.valid || !Number.isFinite(robotPose.posZ) || !Number.isFinite(robotPose.yawRad)) {
      return '定位丢失，请在地图上选取机器狗实际位置和朝向，核对高度后开机定位';
    }
    if (!pointInsideFloor(robotPose, pickerFloor)) return '机器狗当前位置超出地图范围，请核对定位';
    return '';
  }

  // 净空来自本地图的静态栅格，不能据此判断现场感知或运动安全。
  function readWaypointData(data) {
    waypoints = data.waypoints;
    minClearanceM = Number.isFinite(data.minClearanceM) && data.minClearanceM > 0 ? data.minClearanceM : null;
    warningClearanceM = Number.isFinite(data.warningClearanceM) ? data.warningClearanceM : null;
  }

  function clearanceBlocked(point) {
    if (typeof point?.blocked === 'boolean') return point.blocked;
    return minClearanceM != null && Number.isFinite(point?.clearanceM) && point.clearanceM <= minClearanceM;
  }

  function clearanceCaution(point) {
    if (typeof point?.caution === 'boolean') return point.caution;
    return warningClearanceM != null && Number.isFinite(point?.clearanceM)
      && point.clearanceM < warningClearanceM && !clearanceBlocked(point);
  }

  function clearanceDistance(point) {
    const value = point?.clearanceM;
    if (!Number.isFinite(value)) return '';
    if (value >= 1.5) return '≥1.500';
    // 保留毫米精度。若四舍五入会把未达标的值显示成阈值，明确标成小于。
    const rounded = value.toFixed(3);
    if (minClearanceM != null && value < minClearanceM && Number(rounded) >= minClearanceM) {
      return `<${minClearanceM.toFixed(3)}`;
    }
    return rounded;
  }

  function clearanceReason() {
    return '机身转向范围与图上障碍、未知区或边界重叠';
  }

  function clearanceMessage(points) {
    const ids = new Set(points.filter(clearanceBlocked).map(point => point.id));
    if (!ids.size) return '';
    const names = waypoints.flatMap((point, i) => ids.has(point.id) ? [`P${i + 1}`] : []);
    const labels = names.length > 3 ? `${names.slice(0, 3).join('、')} 等 ${names.length} 点` : names.join('、');
    return `${labels} ${clearanceReason()}，禁止导航`;
  }

  function clearanceOption(point, label, value) {
    const blocked = clearanceBlocked(point);
    const distance = clearanceDistance(point);
    const tag = blocked ? '近障' : clearanceCaution(point) ? '提醒' : '';
    const prefix = tag ? `[${tag}${distance ? ' ' + distance + 'm' : ''}] ` : '';
    const option = new Option(prefix + label, value);
    if (blocked) option.className = 'near-obstacle';
    if (distance) option.title = `静态图净空 ${distance} 米${blocked ? '，' + clearanceReason() : ''}`;
    return option;
  }

  function showClearance(element, points) {
    const warning = clearanceMessage(points);
    const distances = points.filter(point => Number.isFinite(point?.clearanceM));
    const closest = distances.reduce((best, point) =>
      !best || point.clearanceM < best.clearanceM ? point : best, null);
    const metric = points.length > 1 ? '各点最小净空' : '静态图净空';
    const caution = !warning && points.some(clearanceCaution);
    element.classList.toggle('blocked', Boolean(warning));
    element.classList.toggle('caution', caution);
    element.hidden = !points.length || !points[0] || (!warning && minClearanceM == null && !closest);
    if (warning) element.textContent = closest && clearanceBlocked(closest)
      ? `${warning}（${metric} ${clearanceDistance(closest)} 米）` : warning;
    else if (distances.length !== points.length || !closest) element.textContent = '未读取全部点位的静态净空，请核对地图和现场。';
    else if (caution) element.textContent = `${metric} ${clearanceDistance(closest)} 米，仅提醒，请留意转弯空间。`;
    else element.textContent = `${metric} ${clearanceDistance(closest)} 米，仅供地图核对。`;
    return warning;
  }

  function routeIssue(points, initializing = false) {
    if (checkingNav) return '正在只读核对任务、速度和停避障状态…';
    const power = window.navPreflight.powerIssue(robotPose);
    if (power) return power;
    if (navCheckRequired) return perceptionIssue || '请点左侧「检查状态」，核实导航、速度及停避障状态';
    if (heightEdited()) return '点位高度已修改，请先保存高度或重新选择原点位';
    const warning = !initializing && clearanceMessage(points);
    if (warning) return warning;
    const issue = liveIssue(initializing);
    if (issue) return issue;
    const battery = !initializing && window.navPreflight.batteryIssue(robotPose);
    if (battery) return battery;
    let previousZ = robotPose.posZ;
    for (const [index, point] of points.entries()) {
      const name = points.length > 1 ? `第 ${index + 1} 点` : '所选点';
      if (!point || !Number.isFinite(point.posZ)) return '请选取目标点并核对高度';
      if ((point.floorId != null && point.floorId !== pickerFloor.floorId)
          || !pointInsideFloor(point, pickerFloor) || !Number.isFinite(point.angleYaw)) {
        return `${name}坐标或朝向无效，请重新取点`;
      }
      if (!initializing && pickerFloor.requireGrid && (Math.abs(point.posZ - robotPose.posZ) > 0.4
          || Math.abs(point.posZ - previousZ) > 0.4)) {
        return `${name}高度 ${fmtTargetNumber(point.posZ)} 米，与当前位置或前一点相差超过 0.4 米，请核实并修改高度或重新取点`;
      }
      previousZ = point.posZ;
    }
    return '';
  }

  function updateNavTargetPanel() {
    const busy = Boolean(activeAction || waypointRequest || pickerPickingYaw || !pickerMapImage);
    checkNavBtn.disabled = busy || checkingNav;
    checkNavBtn.textContent = checkingNav ? '检查中…' : '检查状态';
    const single = routeIssue([selectedNavTarget]);
    const init = routeIssue([selectedNavTarget], true);
    initPoseBtn.disabled = busy || routeMode || Boolean(init);
    sendNavBtn.disabled = busy || routeMode || Boolean(single);
    initPoseBtn.title = init || '仅当所选点就是机器狗实际位置时使用';
    sendNavBtn.title = single || '仅前往所选点';
    const pointWarning = showClearance(pointClearance, [pickerTarget]);
    const hint = (selectedNavTarget && single !== pointWarning && single) || liveIssue();
    navHint.textContent = hint || (pointWarning ? '仍可编辑、保存或删除点位。' : '单点导航只前往所选点。多点巡检请切换到「路线」。');
    navHint.style.color = hint ? '#ffd166' : '#b9e8ff';
    resultEls.ready.textContent = single || '可确认单点导航';
    resultEls.ready.title = resultEls.ready.textContent;
    const saved = selectedRoute();
    const routeWarning = showClearance(routeClearance, pointsInOrder(draftIds));
    const multi = routeLoadError || draftIssue() || (!saved || routeChanged() ? '请先保存路线，再执行' :
      routeIssue(pointsInOrder(saved.waypointIds)));
    navigateSavedBtn.disabled = busy || !routeMode || Boolean(multi);
    navigateSavedBtn.title = multi || '依次前往所选路线的全部点位';
    navigateSavedBtn.textContent = saved && !routeChanged() ? `执行路线（${saved.waypointIds.length} 步）` : '执行路线';
    const lowBattery = window.navPreflight.batteryNotice(robotPose);
    routeUI.hint.textContent = routeWarning && multi === routeWarning ? '可编辑路线，请移除或更换标红的点位。' : multi || lowBattery || '从第 1 步开始，真机确认到达后才发送下一步。';
    routeUI.hint.style.color = multi || lowBattery ? '#ffd166' : '#b9e8ff';
  }

  function updatePickerResultPanel(editingZ = false) {
    const hasTarget = Boolean(pickerTarget);
    const selectedIndex = pickerTarget?.id ? waypoints.findIndex(point => point.id === pickerTarget.id) : -1;
    selectionTitle.textContent = selectedIndex >= 0 ? `所选点 P${selectedIndex + 1} · 已保存`
      : hasTarget ? '所选点 · 取点结果' : '取点结果';
    const hasZ = hasTarget && Number.isFinite(pickerTarget.posZ);
    const mapLabel = pickerFloor?.localOnly ? '未绑定' : navigationMapId(pickerFloor) ?? '--';
    if (headerMapId) headerMapId.textContent = mapLabel;
    if (resultEls.floorId) resultEls.floorId.textContent = hasTarget ? pickerTarget.floorId : '--';
    if (resultEls.mapId) resultEls.mapId.textContent = hasTarget ? mapLabel : '--';
    if (resultEls.frameId) resultEls.frameId.textContent = 'map';
    if (resultEls.posX) resultEls.posX.textContent = hasTarget ? fmtPickerNumber(pickerTarget.posX) : '--';
    if (resultEls.posY) resultEls.posY.textContent = hasTarget ? fmtPickerNumber(pickerTarget.posY) : '--';
    if (!editingZ) resultEls.posZ.value = hasZ ? pickerTarget.posZ : '';
    resultEls.posZ.disabled = !hasTarget || pickerPickingYaw || Boolean(waypointRequest || activeAction);
    if (resultEls.yawRad) resultEls.yawRad.textContent = hasTarget ? fmtPickerNumber(pickerTarget.angleYaw) : '--';
    if (resultEls.yawDeg) resultEls.yawDeg.textContent = hasTarget ? Number(pickerTarget.yawDeg || 0).toFixed(2) : '--';
    if (resultEls.zSource) resultEls.zSource.textContent = hasTarget ? pickerTarget.zSource : '--';
    if (resultEls.areaType) resultEls.areaType.textContent = clearanceBlocked(pickerTarget) ? '静态图净空不足' :
      hasTarget ? pickerTarget.areaType : '未检测';
    if (resultEls.ready) {
      const checkZ = hasZ && (pickerTarget.posZ < pickerFloor.zMin || pickerTarget.posZ > pickerFloor.zMax);
      resultEls.ready.style.color = checkZ ? '#ffd166' : '';
      resultEls.posZ.style.borderColor = checkZ ? '#ffd166' : '';
      if (editingZ) {
        if (checkZ) setPickerStatus(`请核对高度，本层参考范围为 ${pickerFloor.zMin} 至 ${pickerFloor.zMax} 米`, 'busy');
        else if (hasZ) setPickerStatus('高度已填写，可保存到本地图', 'ok');
        else setPickerStatus(pickerFloor.localOnly ? '请填写点位高度 PosZ（米）' : '请填写 PosZ 或取机器狗当前位置', 'busy');
      }
    }
    if (confirmTargetBtn) confirmTargetBtn.disabled = !hasZ || pickerPickingYaw || pickerFloor.localOnly
      || Boolean(waypointRequest || activeAction) || heightEdited();
    updateWaypointControls();
  }

  function setSelectedNavTarget(target) {
    selectedNavTarget = target ? { ...target } : null;
    updateNavTargetPanel();
    renderPickerMap();
  }

  function updateWaypointControls() {
    const locked = Boolean(activeAction || waypointRequest);
    const busy = locked || pickerPickingYaw;
    floorSelectEl.disabled = locked;
    if (mainFloorSelect) mainFloorSelect.disabled = Boolean(activeAction);
    closeBtn.disabled = cancelBtn.disabled = locked;
    pickBtn.disabled = clearBtn.disabled = routeMode || locked;
    clearTargetBtn.disabled = locked || !selectedNavTarget;
    savedPointsSelect.disabled = busy || !pickerMapImage || !waypoints.length;
    savedPointsSelect.value = pickerTarget?.id ?? '';
    savePointBtn.textContent = heightEdited() ? '保存高度' : '保存取点';
    savePointBtn.disabled = busy || !pickerMapImage || Boolean(pickerTarget?.id && !heightEdited())
      || !Number.isFinite(pickerTarget?.posZ);
    deletePointBtn.disabled = busy || !pickerMapImage || !pickerTarget?.id;
    updateRouteControls();
    updateNavTargetPanel();
  }

  function renderWaypointList() {
    const riskCount = waypoints.filter(clearanceBlocked).length;
    clearanceLegend.hidden = !riskCount;
    const limit = minClearanceM != null ? ` · 转向半径约 ${minClearanceM.toFixed(3)} 米` : '';
    clearanceLegend.textContent = `红圈标出 ${riskCount} 个静态净空不足的点${limit}`;
    const options = waypoints.map((point, index) =>
      clearanceOption(point, `P${index + 1} · ${pointCoordinates(point)}`, point.id)
    );
    if (!options.length) options.push(new Option('暂无点位', ''));
    savedPointsSelect.replaceChildren(...options);
    const choices = waypoints.map((point, index) => clearanceOption(point, `P${index + 1} · ${pointCoordinates(point)}`, point.id));
    if (!choices.length) choices.push(new Option('请先在点位页保存点位', ''));
    routeUI.point.replaceChildren(...choices);
    updateWaypointControls();
  }

  function makeWaypointTarget(point, zSource) {
    const { u, v } = floorMapToImage(pickerFloor, point.posX, point.posY);
    return {
      ...pickerImageToMap(u, v),
      ...point,
      yawDeg: point.angleYaw * 180 / Math.PI,
      zSource,
    };
  }

  function selectSavedWaypoint(id) {
    if (activeAction) return;
    const point = waypoints.find(item => item.id === id);
    if (!point) return;
    pickerTarget = makeWaypointTarget(point, '已保存点位');
    setSelectedNavTarget(pickerTarget);
    updatePickerResultPanel();
    setPickerStatus(`已选第 ${waypoints.indexOf(point) + 1} 点 · ${targetSummary(point)}`, 'ok');
  }

  function waypointUrl(floor) {
    return `/api/map/${encodeURIComponent(floor.floorId)}/waypoints`;
  }

  async function fetchWaypoints(url, options) {
    const response = await fetch(url, options);
    const data = await response.json();
    if (!response.ok) {
      throw new Error(data.error || (typeof data.detail === 'string' ? data.detail : `HTTP ${response.status}`));
    }
    return data;
  }

  async function editWaypoint(remove = false) {
    if (routeMode || activeAction || waypointRequest || !pickerMapImage || pickerPickingYaw || !pickerTarget) return;
    const { id, mapId, posX, posY, posZ, angleYaw } = pickerTarget;
    if (remove ? !id : (id && !heightEdited()) || !Number.isFinite(posZ)) return;
    const referenced = remove && routes.find(route => route.waypointIds.includes(id));
    if (referenced) return setPickerStatus(`该点已用于「${referenced.name}」，请先在路线中移除并保存。`, 'error');
    const url = waypointUrl(pickerFloor);
    waypointRequest = fetchWaypoints(id ? `${url}/${id}` : url, {
      method: remove ? 'DELETE' : id ? 'PATCH' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(remove ? {} : id ? { mapId, posZ } : { mapId, posX, posY, posZ, angleYaw }),
    });
    updatePickerResultPanel();
    try {
      const data = await waypointRequest;
      readWaypointData(data);
      if (remove) clearPickerTarget();
      else selectSavedWaypoint(data.id);
      renderWaypointList();
      setPickerStatus(remove ? '已删除点位' : id ? `已保存高度 ${fmtTargetNumber(posZ)} 米` : '已保存到当前地图', 'ok');
    } catch (e) {
      setPickerStatus(`点位操作失败：${e.message}`, 'error');
    } finally {
      waypointRequest = null;
      updatePickerResultPanel();
      renderPickerMap();
    }
  }

  // ---------- 命名路线：草稿独立于已保存路线，允许非连续回访 ----------
  function routesUrl(floor) {
    return `/api/map/${encodeURIComponent(floor.floorId)}/routes`;
  }

  function selectedRoute() {
    return routes.find(route => route.id === selectedRouteId);
  }

  function pointsInOrder(ids) {
    const byId = new Map(waypoints.map(p => [p.id, p]));
    return ids.map(id => byId.get(id));
  }

  function routeChanged() {
    const saved = selectedRoute();
    const ids = saved?.waypointIds || [];
    return routeUI.name.value !== (saved?.name || '') || ids.length !== draftIds.length
      || ids.some((id, i) => id !== draftIds[i]);
  }

  function draftIssue() {
    if (waypoints.length < 2) return '请先在本地图保存至少 2 个点位';
    const name = routeUI.name.value.trim();
    if (!name) return '请输入路线名称';
    if (routes.some(route => route.id !== selectedRouteId && route.name === name)) return '本地图已有同名路线，请修改名称';
    if (draftIds.length < 2) return '至少加入 2 个点位，允许间隔后再次前往同一点';
    if (draftIds.some((id, i) => i && id === draftIds[i - 1])) return '相邻的两步不能是同一点，请调整顺序';
    if (pointsInOrder(draftIds).some(point => !point)) return '路线引用了本图不存在的点位，请移除相应步骤';
    return '';
  }

  function mayDiscardRoute() {
    return !routeChanged() || window.confirm('当前路线有未保存的修改。确认放弃这些修改？');
  }

  function pointCoordinates(point) {
    return `X ${point.posX.toFixed(2)}   Y ${point.posY.toFixed(2)}   Z ${point.posZ.toFixed(2)}`;
  }

  function updateRouteControls() {
    const busy = Boolean(activeAction || waypointRequest || pickerPickingYaw);
    routeUI.pointsTab.disabled = routeUI.routesTab.disabled = busy;
    const locked = busy || !pickerMapImage || Boolean(routeLoadError);
    const index = routeUI.steps.selectedIndex;
    const dirty = routeChanged();
    routeUI.select.disabled = locked || !routes.length;
    routeUI.name.disabled = routeUI.create.disabled = locked;
    routeUI.steps.disabled = locked || !draftIds.length;
    routeUI.point.disabled = locked || !waypoints.length;
    const repeated = draftIds.length > 0 && draftIds[draftIds.length - 1] === Number(routeUI.point.value);
    routeUI.add.disabled = routeUI.point.disabled || repeated;
    routeUI.add.title = repeated ? '不能连续加入同一点位' : '追加至路线末尾';
    routeUI.up.disabled = locked || index <= 0;
    routeUI.down.disabled = locked || index < 0 || index >= draftIds.length - 1;
    routeUI.remove.disabled = locked || index < 0 || !draftIds.length;
    routeUI.delete.disabled = locked || !selectedRoute() || dirty;
    routeUI.revert.disabled = locked || !dirty;
    routeUI.save.disabled = locked || !dirty || Boolean(draftIssue());
    routeUI.label.textContent = `执行顺序 · ${draftIds.length} 步${dirty ? ' · 未保存' : ''}`;
  }

  function renderSteps(index = 0) {
    const options = pointsInOrder(draftIds).map((point, i) => {
      const label = point ? `P${waypoints.indexOf(point) + 1}   ${pointCoordinates(point)}` : '点位已失效';
      return clearanceOption(point, `${i + 1}.   ${label}`, i);
    });
    if (!options.length) options.push(new Option('在上方选点，点击「加入路线」', ''));
    routeUI.steps.replaceChildren(...options);
    routeUI.steps.selectedIndex = draftIds.length ? Math.max(0, Math.min(index, draftIds.length - 1)) : -1;
    updateRouteControls();
    updateNavTargetPanel();
  }

  function showRoute(id) {
    const saved = routes.find(route => route.id === id);
    selectedRouteId = saved?.id ?? null;
    draftIds = saved ? [...saved.waypointIds] : [];
    routeUI.name.value = saved?.name ?? '';
    const options = routes.map(route => {
      const points = pointsInOrder(route.waypointIds);
      const tag = points.some(clearanceBlocked) ? '[净空不足] ' : points.some(clearanceCaution) ? '[提醒] ' : '';
      return new Option(`${tag}${route.name} · ${route.waypointIds.length} 步`, route.id);
    });
    if (!saved) options.unshift(new Option('新路线 · 尚未保存', ''));
    routeUI.select.replaceChildren(...options);
    routeUI.select.value = selectedRouteId ?? '';
    routeUI.point.selectedIndex = 0;
    renderSteps();
    if (routeMode) {
      setPickerStatus(routeLoadError || (saved ? '可修改名称或调整步骤，保存后生效。' : '按需要的顺序逐个加入点位。'),
        routeLoadError ? 'error' : '');
      fitRouteView();
    }
  }

  function switchPickerTab(showRoutes) {
    if (routeMode === showRoutes || activeAction || waypointRequest || pickerPickingYaw) return;
    if (showRoutes && heightEdited()) return setPickerStatus('请先保存点位高度，或重新选择原点位以撤销修改。', 'busy');
    if (!showRoutes && !mayDiscardRoute()) return;
    if (checkingNav) setPickerStatus('已切换页面，请重新检查当前选择。');
    routeMode = showRoutes;
    setPickerMode('browse');
    routeUI.pointsTab.setAttribute('aria-pressed', String(!routeMode));
    routeUI.routesTab.setAttribute('aria-pressed', String(routeMode));
    routeUI.pointsPanel.hidden = routeMode;
    routeUI.panel.hidden = routeUI.legend.hidden = !routeMode;
    pickBtn.hidden = poseBtn.hidden = clearBtn.hidden = routeMode;
    resizePickerCanvas();
    showRoute(selectedRouteId);
    updateWaypointControls();
    if (!routeMode) {
      // 从路线页切图时，点位页尚未展示新地图的首个点。
      if (!pickerTarget && waypoints.length) selectSavedWaypoint(waypoints[0].id);
      fitPickerMap();
    }
  }

  function changeStep(action) {
    if (!routeMode || activeAction || waypointRequest || !pickerMapImage || routeLoadError) return;
    let index = routeUI.steps.selectedIndex;
    if (action === 'append') {
      const id = Number(routeUI.point.value);
      if (!waypoints.some(point => point.id === id) || id === draftIds[draftIds.length - 1]) return;
      index = draftIds.push(id) - 1;
    } else if (index >= 0 && index < draftIds.length) {
      if (action === 'remove') draftIds.splice(index, 1);
      else {
        const other = index + (action === 'up' ? -1 : 1);
        if (other < 0 || other >= draftIds.length) return;
        [draftIds[index], draftIds[other]] = [draftIds[other], draftIds[index]];
        index = other;
      }
    }
    renderSteps(index);
    setPickerStatus(routeChanged() ? '路线已修改，保存后才可执行。' : '已恢复保存时的步骤。', 'busy');
    fitRouteView();
  }

  async function writeRoute(remove = false) {
    if (!routeMode || activeAction || waypointRequest || !pickerMapImage || routeLoadError) return;
    const saved = selectedRoute();
    if (remove) {
      if (!saved || routeChanged() || !window.confirm(`确认删除路线「${saved.name}」？本地图中的点位会保留。`)) return;
    } else if (!routeChanged() || draftIssue()) return;
    const url = routesUrl(pickerFloor);
    const body = { mapId: pickerFloor.mapId, name: routeUI.name.value.trim(), waypointIds: draftIds };
    waypointRequest = fetchWaypoints(saved ? `${url}/${saved.id}` : url, {
      method: remove ? 'DELETE' : saved ? 'PUT' : 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: remove ? undefined : JSON.stringify(body),
    });
    updateWaypointControls();
    try {
      const data = await waypointRequest;
      routes = data.routes;
      showRoute(remove ? routes[0]?.id : data.id);
      setPickerStatus(remove ? '路线已删除，点位已保留。' : `已保存「${body.name}」，共 ${draftIds.length} 步。`, 'ok');
    } catch (error) {
      setPickerStatus(`路线操作失败：${error.message}`, 'error');
    } finally {
      waypointRequest = null;
      updateWaypointControls();
    }
  }


  // ---------- 绘制 ----------
  function pickerImageToScreen(u, v) {
    return { x: u * pickerScale + pickerOffsetX, y: v * pickerScale + pickerOffsetY };
  }

  function drawTargetMarker(context, x, y, radius = 5) {
    context.save();
    context.strokeStyle = 'rgba(255,255,255,.92)';
    context.fillStyle = '#ff385c';
    context.lineWidth = 2;
    context.beginPath();
    context.arc(x, y, radius, 0, Math.PI * 2);
    context.fill();
    context.stroke();
    context.strokeStyle = 'rgba(255,56,92,.86)';
    context.beginPath();
    const crossSize = 8;
    context.moveTo(x - crossSize, y);
    context.lineTo(x + crossSize, y);
    context.moveTo(x, y - crossSize);
    context.lineTo(x, y + crossSize);
    context.stroke();
    context.restore();
  }

  function drawDirectionArrow(context, startX, startY, endX, endY, color = '#ffd166') {
    const length = Math.hypot(endX - startX, endY - startY);
    if (!Number.isFinite(length) || length < 1) return;
    const angle = Math.atan2(endY - startY, endX - startX);
    const headLength = 7;
    context.save();
    context.strokeStyle = color;
    context.fillStyle = color;
    context.lineWidth = 2;
    context.lineCap = 'round';
    context.lineJoin = 'round';
    context.beginPath();
    context.moveTo(startX, startY);
    context.lineTo(endX, endY);
    context.stroke();
    context.beginPath();
    context.moveTo(endX, endY);
    context.lineTo(endX - headLength * Math.cos(angle - 0.45), endY - headLength * Math.sin(angle - 0.45));
    context.lineTo(endX - headLength * Math.cos(angle + 0.45), endY - headLength * Math.sin(angle + 0.45));
    context.closePath();
    context.fill();
    context.restore();
  }

  function drawTargetWithDirection(context, target, imageToScreenFn, markerRadius = 5) {
    if (!target || !imageToScreenFn) return;
    const start = imageToScreenFn(target.imageX, target.imageY);
    let end = null;
    if (Number.isFinite(Number(target.directionImageX)) && Number.isFinite(Number(target.directionImageY))) {
      end = imageToScreenFn(target.directionImageX, target.directionImageY);
    } else if (Number.isFinite(Number(target.angleYaw))) {
      const arrowLen = 32;
      end = { x: start.x + Math.cos(target.angleYaw) * arrowLen, y: start.y - Math.sin(target.angleYaw) * arrowLen };
    }
    if (end) {
      const arrowLen = 32;
      const dx = end.x - start.x;
      const dy = end.y - start.y;
      const length = Math.hypot(dx, dy);
      if (Number.isFinite(length) && length > 0.5) {
        end = { x: start.x + dx / length * arrowLen, y: start.y + dy / length * arrowLen };
        drawDirectionArrow(context, start.x, start.y, end.x, end.y);
      }
    }
    drawTargetMarker(context, start.x, start.y, markerRadius);
  }

  function pickerRobotImagePoint() {
    if (!pickerMapImage || !robotPoseIsOnFloor(robotPose, pickerFloor)
        || performance.now() - poseReceivedAt >= robotPoseTimeoutMs || !Number.isFinite(robotPose.yawRad)) return null;
    const imagePoint = floorMapToImage(pickerFloor, robotPose.posX, robotPose.posY);
    if (
      !imagePoint ||
      !Number.isFinite(imagePoint.u) ||
      !Number.isFinite(imagePoint.v) ||
      imagePoint.u < 0 ||
      imagePoint.v < 0 ||
      imagePoint.u > pickerFloor.width ||
      imagePoint.v > pickerFloor.height
    ) {
      return null;
    }
    return imagePoint;
  }

  function drawPickerRobotMarker(imagePoint) {
    if (!imagePoint) return;
    const screen = pickerImageToScreen(imagePoint.u, imagePoint.v);
    const yaw = robotPose.yawRad;
    const size = 13;
    const cos = Math.cos(yaw);
    const sin = -Math.sin(yaw);
    ctx.save();
    const glow = ctx.createRadialGradient(screen.x, screen.y, 2, screen.x, screen.y, size * 1.8);
    glow.addColorStop(0, 'rgba(55,240,178,.38)');
    glow.addColorStop(1, 'rgba(55,240,178,0)');
    ctx.fillStyle = glow;
    ctx.beginPath();
    ctx.arc(screen.x, screen.y, size * 1.8, 0, Math.PI * 2);
    ctx.fill();
    ctx.fillStyle = '#37f0b2';
    ctx.strokeStyle = '#133254';
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(screen.x + cos * size, screen.y + sin * size);
    ctx.lineTo(screen.x + Math.cos(yaw + 2.55) * size * .78, screen.y - Math.sin(yaw + 2.55) * size * .78);
    ctx.lineTo(screen.x - cos * size * .25, screen.y - sin * size * .25);
    ctx.lineTo(screen.x + Math.cos(yaw - 2.55) * size * .78, screen.y - Math.sin(yaw - 2.55) * size * .78);
    ctx.closePath();
    ctx.fill();
    ctx.stroke();
    if (routeMode) {
      ctx.font = 'bold 12px Microsoft YaHei, sans-serif';
      ctx.textAlign = 'center';
      ctx.lineWidth = 4;
      ctx.strokeText('机器狗', screen.x, screen.y + 31);
      ctx.fillText('机器狗', screen.x, screen.y + 31);
    }
    ctx.restore();
  }

  // 仅作读图提示。检查上报中心所在格和相邻格，不使用屏幕缩放后的图像。
  const gridSample = document.createElement('canvas');
  gridSample.width = gridSample.height = 3;
  const gridContext = gridSample.getContext('2d', { willReadFrequently: true });
  function nearStaticBlackCell({ u, v }) {
    if (!gridContext || pickerMapImage.naturalWidth !== pickerFloor.width
        || pickerMapImage.naturalHeight !== pickerFloor.height) return false;
    const left = Math.floor(u) - 1, top = Math.floor(v) - 1;
    gridContext.clearRect(0, 0, 3, 3);
    gridContext.drawImage(pickerMapImage, -left, -top);
    let pixels;
    try {
      pixels = gridContext.getImageData(0, 0, 3, 3).data;
    } catch {
      return false; // 跨域图片仍可显示坐标
    }
    for (let i = 0; i < 9; i++) {
      const k = i * 4;
      if (pixels[k + 3] !== 255 || pixels[k] || pixels[k + 1] || pixels[k + 2]) continue;
      const x = left + i % 3, y = top + Math.floor(i / 3);
      if (Math.hypot(Math.max(x - u, u - x - 1, 0), Math.max(y - v, v - y - 1, 0)) < 1) return true;
    }
    return false;
  }

  function updateRobotMapLabel() {
    const floor = floors.find(item => robotPoseIsOnFloor(robotPose, item));
    const here = pickerRobotImagePoint();
    const nearBlack = here && nearStaticBlackCell(here);
    poseNote.classList.toggle('warn', Boolean(nearBlack));
    poseNote.textContent = nearBlack ? '上报中心距静态黑格不足一格，请先核对现场位置和朝向'
      : here ? '绿箭头表示上报位置，请对照现场核实' : '当前地图暂无可显示的真机位置';
    if (here) {
      const { posX, posY, posZ, yawRad } = robotPose;
      const heading = (yawRad * 180 / Math.PI).toFixed(1);
      robotMapLabel.textContent = `真机上报 · X ${posX.toFixed(2)}  Y ${posY.toFixed(2)}  Z ${posZ.toFixed(3)} 米 · 朝向 ${heading}°`;
      robotMapLabel.style.color = '#9df0bf';
      return;
    }
    let text;
    if (!robotPose) text = '未收到定位';
    else if (!robotPose.valid) text = robotPose.motionState >= 0 ? '定位丢失' : '离线';
    else if (performance.now() - poseReceivedAt >= robotPoseTimeoutMs) text = '上报已过期';
    else if (floor === pickerFloor && floor) text = pickerMapImage ? '无法显示上报位姿' : '等待地图';
    else if (robotPose.grid) text = floor ? `上报栅格对应 ${floor.displayName}` : '当前地图未确认';
    else if (robotPose.mapId != null) text = `${floor?.displayName || '未配置'} · 上报 ID ${robotPose.mapId}`;
    else text = floor ? `${floor.displayName} · 按高度推测` : '无法按高度判层';
    robotMapLabel.textContent = `机器狗 · ${text}`;
    robotMapLabel.style.color = !floor ? '#b9cde1' : floor === pickerFloor ? '#9df0bf' : '#ffd166';
  }

  function fitRouteView() {
    if (!routeMode || !pickerMapImage || !waypoints.length) return fitPickerMap();
    // 按当前路线取景，给两侧编号和底部图例留白。
    const included = new Set(draftIds);
    const points = waypoints.filter(point => !included.size || included.has(point.id));
    if (!points.length) return fitPickerMap();
    const image = points.map(point => floorMapToImage(pickerFloor, point.posX, point.posY));
    const robot = pickerRobotImagePoint();
    if (activeAction?.navigating && robot) image.push(robot);
    const xs = image.map(point => point.u);
    const ys = image.map(point => point.v);
    const left = Math.min(...xs), right = Math.max(...xs);
    const top = Math.min(...ys), bottom = Math.max(...ys);
    const minimumSpan = 6 / pickerFloor.resolution;
    const legend = routeUI.legend.offsetHeight + 12;
    const topInset = clearanceLegend.hidden ? 0 : clearanceLegend.offsetHeight + 10;
    pickerScale = Math.max(0.05, Math.min(24, (canvas.width - 100) / Math.max(minimumSpan, right - left),
      (canvas.height - legend - topInset - 78) / Math.max(minimumSpan, bottom - top)));
    pickerOffsetX = (canvas.width - (right + left) * pickerScale) / 2;
    pickerOffsetY = (canvas.height - legend + topInset - (bottom + top) * pickerScale) / 2;
    renderPickerMap();
  }

  function drawClearanceWarnings() {
    if (clearanceLegend.hidden) return;
    ctx.save();
    ctx.fillStyle = 'rgba(237, 28, 65, .22)';
    const radius = minClearanceM == null ? 12 : minClearanceM * pickerScale / pickerFloor.resolution;
    for (const point of waypoints) {
      if (!clearanceBlocked(point)) continue;
      const { u, v } = floorMapToImage(pickerFloor, point.posX, point.posY);
      const { x, y } = pickerImageToScreen(u, v);
      ctx.beginPath();
      ctx.arc(x, y, radius, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = '#fff';
      ctx.lineWidth = 4;
      ctx.stroke();
      ctx.strokeStyle = '#c3123b';
      ctx.lineWidth = 2;
      ctx.stroke();
    }
    ctx.restore();
  }

  function drawRouteOverlay(robotImagePoint) {
    const positions = new Map();
    waypoints.forEach((point, i) => {
      const { u, v } = floorMapToImage(pickerFloor, point.posX, point.posY);
      positions.set(point.id, { ...pickerImageToScreen(u, v), label: `P${i + 1}`, steps: [], blocked: clearanceBlocked(point) });
    });
    ctx.save();
    ctx.lineJoin = ctx.lineCap = 'round';
    const legs = new Set(draftIds.slice(1).map((id, i) => `${draftIds[i]}:${id}`));
    draftIds.forEach((id, i) => {
      const p = positions.get(id);
      if (!p) return;
      p.steps.push(i + 1);
      const prev = positions.get(draftIds[i - 1]);
      if (!prev) return;
      const dx = p.x - prev.x, dy = p.y - prev.y;
      const length = Math.hypot(dx, dy);
      if (length < 1) return;
      ctx.save();
      ctx.translate(prev.x, prev.y);
      ctx.rotate(Math.atan2(dy, dx));
      // 双向复用同一段时向行进方向的右侧偏移，去程和回程箭头各自可见。
      if (legs.has(`${id}:${draftIds[i - 1]}`)) ctx.translate(0, 4);
      ctx.beginPath();
      ctx.moveTo(0, 0);
      ctx.lineTo(length, 0);
      ctx.strokeStyle = '#122440';
      ctx.lineWidth = 6;
      ctx.stroke();
      ctx.strokeStyle = '#ffb429';
      ctx.lineWidth = 3;
      ctx.stroke();
      if (length > 34) {
        ctx.translate(length * 0.5, 0);
        ctx.beginPath();
        ctx.moveTo(9, 0);
        ctx.lineTo(-6, -7);
        ctx.lineTo(-3, 0);
        ctx.lineTo(-6, 7);
        ctx.closePath();
        ctx.lineWidth = 2;
        ctx.strokeStyle = '#122440';
        ctx.stroke();
        ctx.fillStyle = '#ffbe30';
        ctx.fill();
      }
      ctx.restore();
    });
    drawPickerRobotMarker(robotImagePoint);
    const highlighted = draftIds[activeAction?.routeIndex ?? routeUI.steps.selectedIndex];
    ctx.font = 'bold 13px sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    for (const [id, p] of positions) {
      const chosen = p.steps.length > 0;
      const order = p.steps.length > 3 ? `${p.steps[0]}…${p.steps[p.steps.length - 1]}` : p.steps.join('·');
      const radius = chosen ? Math.max(12, ctx.measureText(order).width / 2 + 5) : 5;
      ctx.beginPath();
      ctx.ellipse(p.x, p.y, radius, chosen ? 12 : 5, 0, 0, 2 * Math.PI);
      ctx.fillStyle = p.blocked ? '#c3123b' : highlighted === id ? '#ffb429' : chosen ? '#154598' : '#587086';
      ctx.fill();
      ctx.strokeStyle = '#0b1b35';
      ctx.lineWidth = 2;
      ctx.stroke();
      if (chosen) {
        ctx.fillStyle = highlighted === id && !p.blocked ? '#0b1b35' : '#ffffff';
        ctx.fillText(order, p.x, p.y);
      }
      ctx.lineWidth = 4;
      if (p.blocked) ctx.strokeStyle = '#9f0d31';
      ctx.strokeText(p.label, p.x, p.y - (chosen ? 23 : 14));
      ctx.fillStyle = '#ffffff';
      ctx.fillText(p.label, p.x, p.y - (chosen ? 23 : 14));
    }
    ctx.restore();
  }

  function renderPickerMap() {
    if (!ctx || !canvas) return;
    const robotImagePoint = pickerRobotImagePoint();
    poseBtn.disabled = !robotImagePoint || Boolean(activeAction || waypointRequest) || pickerPickingYaw;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.fillStyle = '#061f42';
    ctx.fillRect(0, 0, canvas.width, canvas.height);
    if (!pickerMapImage || !pickerFloor) {
      ctx.fillStyle = '#9ccfff';
      ctx.font = '13px Microsoft YaHei, sans-serif';
      ctx.fillText('等待地图资源...', 18, 28);
      return;
    }
    ctx.save();
    ctx.translate(pickerOffsetX, pickerOffsetY);
    ctx.scale(pickerScale, pickerScale);
    ctx.imageSmoothingEnabled = pickerScale < 4;
    ctx.drawImage(pickerMapImage, 0, 0);
    ctx.strokeStyle = '#21c9ff';
    ctx.lineWidth = 2 / Math.max(pickerScale, 0.01);
    ctx.strokeRect(0, 0, pickerFloor.width, pickerFloor.height);
    ctx.restore();
    drawClearanceWarnings();
    if (routeMode) {
      drawRouteOverlay(robotImagePoint);
      return;
    }
    ctx.save();
    ctx.font = 'bold 13px Microsoft YaHei, sans-serif';
    ctx.fillStyle = '#9df0bf';
    ctx.strokeStyle = '#061f42';
    ctx.lineWidth = 3;
    waypoints.forEach((point, index) => {
      const { u, v } = floorMapToImage(pickerFloor, point.posX, point.posY);
      const { x, y } = pickerImageToScreen(u, v);
      ctx.strokeStyle = clearanceBlocked(point) ? '#a30f31' : '#061f42';
      ctx.fillStyle = clearanceBlocked(point) ? '#fff' : '#9df0bf';
      ctx.beginPath();
      ctx.arc(x, y, 5, 0, Math.PI * 2);
      ctx.stroke();
      ctx.fill();
      ctx.strokeText(`P${index + 1}`, x + 8, y - 7);
      ctx.fillText(`P${index + 1}`, x + 8, y - 7);
    });
    ctx.restore();
    if (pickerPickingYaw && pickerPickStart && pickerPickEnd) {
      const previewTarget = buildPickerTargetFromImages(pickerPickStart, pickerPickEnd, '拖动中，松开后确认');
      drawTargetWithDirection(ctx, previewTarget, pickerImageToScreen, 5);
    } else if (pickerTarget) {
      drawTargetWithDirection(ctx, pickerTarget, pickerImageToScreen, 5);
    }
    drawPickerRobotMarker(robotImagePoint);
  }

  function fitPickerMap() {
    if (!canvas || !pickerFloor || !pickerMapImage) { renderPickerMap(); return; }
    pickerScale = Math.min(canvas.width / pickerFloor.width, canvas.height / pickerFloor.height) * 0.96;
    pickerOffsetX = (canvas.width - pickerFloor.width * pickerScale) / 2;
    pickerOffsetY = (canvas.height - pickerFloor.height * pickerScale) / 2;
    renderPickerMap();
  }

  function centerPickerAtImagePoint(u, v, meters = 15) {
    if (!canvas || !pickerFloor) return false;
    const resolution = Number(pickerFloor.resolution) || 1;
    const viewPixels = meters / resolution;
    if (!Number.isFinite(viewPixels) || viewPixels <= 0) return false;
    pickerScale = Math.min(canvas.width / viewPixels, canvas.height / viewPixels);
    pickerScale = Math.max(0.05, Math.min(30, pickerScale));
    pickerOffsetX = canvas.width / 2 - u * pickerScale;
    pickerOffsetY = canvas.height / 2 - v * pickerScale;
    renderPickerMap();
    return true;
  }

  function centerPickerOnRobotOrFit() {
    if (routeMode) return fitRouteView();
    const point = pickerRobotImagePoint();
    if (point) {
      centerPickerAtImagePoint(point.u, point.v, 15);
      return;
    }
    fitPickerMap();
  }

  // ---------- 模式与画布 ----------
  function setPickerMode(mode) {
    pickerMode = mode === 'pick' ? 'pick' : 'browse';
    if (pickerTarget?.readyState === '拖动中，松开后确认') {
      pickerTarget = null;
      updatePickerResultPanel();
      renderPickerMap();
    }
    pickerPickingYaw = false;
    pickerPickStart = null;
    pickerPickEnd = null;
    pickerPickStartScreen = null;
    browseBtn?.classList.toggle('active', pickerMode === 'browse');
    pickBtn?.classList.toggle('active', pickerMode === 'pick');
    canvasWrap?.classList.toggle('pick-mode', pickerMode === 'pick');
    canvasWrap.style.cursor = '';
  }

  function resizePickerCanvas() {
    if (!canvasWrap || !canvas) return;
    const rect = canvasWrap.getBoundingClientRect();
    canvas.width = Math.max(1, Math.floor(rect.width));
    canvas.height = Math.max(1, Math.floor(rect.height));
    renderPickerMap();
  }

  function screenToPickerImage(clientX, clientY) {
    if (!canvas || !pickerFloor || !pickerMapImage || !Number.isFinite(pickerScale) || pickerScale <= 0) return null;
    const rect = canvas.getBoundingClientRect();
    const canvasX = clientX - rect.left;
    const canvasY = clientY - rect.top;
    const imageX = (canvasX - pickerOffsetX) / pickerScale;
    const imageY = (canvasY - pickerOffsetY) / pickerScale;
    if (imageX < 0 || imageY < 0 || imageX > pickerFloor.width || imageY > pickerFloor.height) return null;
    return { u: imageX, v: imageY };
  }

  function pickerImageToMap(u, v) {
    return floorImageToMap(pickerFloor, u, v);
  }

  function beginPickerYaw(event) {
    if (event.button !== 0 || pickerMode !== 'pick' || waypointRequest || activeAction) return;
    const img = screenToPickerImage(event.clientX, event.clientY);
    if (!img) { setPickerStatus('请点击地图有效区域', 'error'); return; }
    pickerPickingYaw = true;
    setSelectedNavTarget(null);
    pickerPickStart = img;
    pickerPickEnd = img;
    pickerPickStartScreen = { x: event.clientX, y: event.clientY };
    pickerTarget = buildPickerTargetFromImages(pickerPickStart, pickerPickEnd, '拖动中，松开后确认');
    updatePickerResultPanel();
    renderPickerMap();
  }

  function updatePickerYaw(event) {
    if (!pickerPickingYaw || pickerMode !== 'pick' || !pickerPickStart) return;
    const img = screenToPickerImage(event.clientX, event.clientY);
    if (!img) return;
    pickerPickEnd = img;
    pickerTarget = buildPickerTargetFromImages(pickerPickStart, pickerPickEnd, '拖动中，松开后确认');
    updatePickerResultPanel();
    renderPickerMap();
  }

  function finishPickerYaw(event) {
    if (!pickerPickingYaw || pickerMode !== 'pick' || !pickerPickStart) return;
    const releaseImg = screenToPickerImage(event.clientX, event.clientY);
    if (releaseImg) pickerPickEnd = releaseImg;
    const dragPixels = pickerPickStartScreen
      ? Math.hypot(event.clientX - pickerPickStartScreen.x, event.clientY - pickerPickStartScreen.y)
      : 0;
    if (!pickerPickEnd || dragPixels < 8) {
      pickerPickEnd = { u: pickerPickStart.u + 20, v: pickerPickStart.v };
    }
    pickerPickingYaw = false;
    pickerTarget = buildPickerTargetFromImages(pickerPickStart, pickerPickEnd, '已生成，可开始导航');
    if (pickerTarget) setSelectedNavTarget(pickerTarget);
    updatePickerResultPanel();
    renderPickerMap();
    if (pickerTarget) {
      const hasZ = Number.isFinite(pickerTarget.posZ);
      const zHint = pickerFloor.localOnly ? '请填写该点在地图中的高度，填好后即可保存' : '请填写 PosZ 或取机器狗当前位置';
      setPickerStatus(hasZ ? '已取点，可保存到本地图' : zHint, hasZ ? 'ok' : 'busy');
    }
  }

  function pickRobotPosition() {
    if (!pickerRobotImagePoint() || activeAction || waypointRequest || pickerPickingYaw) return;
    const { posX, posY, posZ, yawRad } = robotPose;
    pickerTarget = makeWaypointTarget({ posX, posY, posZ, angleYaw: navigateYawNormalize(yawRad) }, '机器狗定位');
    setSelectedNavTarget(pickerTarget);
    updatePickerResultPanel();
    setPickerStatus('已取实时位置，可保存到本地图', 'ok');
  }

  function clearPickerTarget() {
    pickerTarget = null;
    selectedNavTarget = null;
    pickerPickStart = null;
    pickerPickEnd = null;
    pickerPickingYaw = false;
    pickerPickStartScreen = null;
    updatePickerResultPanel();
    updateNavTargetPanel();
    renderPickerMap();
  }

  function clearNavTarget() {
    clearPickerTarget();
    setPickerStatus('已清除目标', '');
  }

  // ---------- 地图加载 ----------
  async function ensureFloors() {
    if (floorsLoaded && floors.length) return floors;
    try {
      const response = await fetch('/api/map/floors');
      const data = await response.json();
      floors = data.floors || [];
      defaultFloorId = floors.find(f => f.floorId === data.defaultFloorId)?.floorId;
      floorsLoaded = true;
    } catch (e) {
      floors = [];
      setPickerStatus(`地图接口异常：${e?.message || e}`, 'error');
    }
    return floors;
  }

  function populatePickerFloors() {
    if (!floorSelectEl) return;
    floorSelectEl.replaceChildren(...floors.map(floor => new Option(floor.displayName, floor.floorId)));
  }

  async function loadPickerFloor(floorId) {
    if (activeAction || waypointRequest || !mayDiscardRoute()) {
      floorSelectEl.value = pickerFloor?.floorId ?? '';
      return false;
    }
    const floor = floors.find(item => item.floorId === floorId);
    if (!floor) return false;
    const loadId = ++pickerLoadId;
    pickerFloor = floor;
    pickerMapImage = null;
    updateRobotMapLabel();
    pickerDragging = false;
    pickerDragStart = null;
    canvasWrap.style.cursor = '';
    waypoints = [];
    minClearanceM = null;
    warningClearanceM = null;
    routes = [];
    routeLoadError = '';
    statusEl.textContent = '';
    showRoute(null);
    floorSelectEl.value = floor.floorId;
    resultEls.posZ.placeholder = floor.requireGrid ? '平地参考 0 米' :
      floor.localOnly ? '输入高度（米）' : `参考 ${floor.zMin} 至 ${floor.zMax} 米`;
    clearPickerTarget();
    renderWaypointList();
    setPickerStatus(`正在加载 ${floor.displayName}`, 'busy');
    const loadImage = new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error('地图图片加载失败'));
      img.src = `${floor.image}?t=${Date.now()}`;
    });
    const [image, points, savedRoutes] = await Promise.allSettled([
      loadImage, fetchWaypoints(waypointUrl(floor)), fetchWaypoints(routesUrl(floor)),
    ]);
    if (loadId !== pickerLoadId || modal.hidden) return false;
    if (image.status === 'rejected') {
      setPickerStatus(image.reason.message, 'error');
      return false;
    }
    pickerMapImage = image.value;
    updateRobotMapLabel();
    if (points.status === 'fulfilled') readWaypointData(points.value);
    if (savedRoutes.status === 'fulfilled' && Array.isArray(savedRoutes.value.routes)) routes = savedRoutes.value.routes;
    else routeLoadError = `路线读取失败：${savedRoutes.reason?.message || '接口响应无效'}，请重新加载地图`;
    renderWaypointList();
    showRoute(routes[0]?.id);
    if (!routeMode) fitPickerMap();
    if (mainFloorSelect && mainFloorSelect.value !== floorId
        && Array.from(mainFloorSelect.options).some(option => option.value === floorId)) {
      mainFloorSelect.value = floorId;
      mainFloorSelect.dispatchEvent(new Event('change', { bubbles: true }));
    }
    if (points.status === 'rejected') setPickerStatus(`点位读取失败：${points.reason.message}`, 'error');
    else if (!routeMode && waypoints.length) selectSavedWaypoint(waypoints[0].id);
    else if (!routeMode) setPickerStatus(`已切换到 ${floor.displayName}，尚未保存点位`, 'ok');
    return true;
  }

  function connectRobotPose() {
    unsubscribePose = MapView?.subscribePose((pose, receivedAt) => {
      robotPose = pose;
      poseReceivedAt = receivedAt;
      updateRobotMapLabel();
      updateNavTargetPanel();
      const run = activeAction;
      if (run?.navigating && !run.stopReason) {
        // A missing telemetry sample is not a valid live pose. Never dispatch from stale data.
        const missing = !pose || (pose.motionState === -1 && !pose.valid && pose.mapId == null && !pose.grid);
        const now = performance.now();
        if (missing) run.poseDeadline ??= now + robotPoseTimeoutMs;
        if (run.poseDeadline != null && now >= run.poseDeadline) {
          run.stopReason = '实时定位通信超时';
        } else if (!missing) {
          run.poseDeadline = null;
          run.stopReason = liveIssue();
        }
        if (run.stopReason) {
          navProgress.textContent = `${run.stopReason}。不再发送后续点，请取消导航并核实机器狗状态。`;
          setPickerStatus(navProgress.textContent, 'error');
          navNotice.textContent = defaultNavNotice;
        } else {
          const text = missing ? '等待实时定位更新，暂不发送下一点。'
            : window.navPreflight.progress(run, pose.navHandoff);
          if (text && text !== navProgress.textContent) {
            navProgress.textContent = text;
            setPickerStatus(text, 'busy');
          }
          navNotice.textContent = pose?.navWarning ? `提醒 · ${pose.navWarning}，请现场监护。` : defaultNavNotice;
        }
      }
      if (!modal.hidden) renderPickerMap();
    });
  }

  function disconnectRobotPose() {
    unsubscribePose?.();
    unsubscribePose = null;
    robotPose = null;
    poseReceivedAt = -Infinity;
  }

  // ---------- 动作 ----------
  async function openMapPicker() {
    await ensureFloors();
    if (!floors.length) {
      setPickerStatus('地图资源尚未就绪，无法打开取点地图', 'error');
      return;
    }
    if (waypointRequest) await waypointRequest.catch(() => {});
    if (!modal.hidden) return;
    populatePickerFloors();
    modal.hidden = false;
    document.body.style.overflow = 'hidden';
    setPickerMode('browse');
    connectRobotPose();
    const floorId = mainFloorSelect?.value || pickerFloor?.floorId || defaultFloorId || floors[0].floorId;
    resizePickerCanvas();
    if (await loadPickerFloor(floorId)) centerPickerOnRobotOrFit();
  }

  function closeMapPicker() {
    if (!modal || activeAction || waypointRequest || !mayDiscardRoute()) return;
    if (routeMode) {
      showRoute(selectedRouteId);
      switchPickerTab(false);
    }
    pickerLoadId += 1;
    modal.hidden = true;
    document.body.style.overflow = '';
    pickerDragging = false;
    pickerDragStart = null;
    pickerPickingYaw = false;
    pickerPickStart = null;
    pickerPickEnd = null;
    pickerPickStartScreen = null;
    disconnectRobotPose();
  }

  function confirmPickerTarget() {
    if (activeAction || heightEdited() || pickerFloor?.localOnly || !Number.isFinite(pickerTarget?.posZ)) return;
    const target = { ...pickerTarget };
    setSelectedNavTarget(target);
    setPickerStatus(`已设为导航目标：${targetSummary(target)}`, 'ok');
  }

  function setActiveAction(action) {
    activeAction = action;
    if (action) setPickerMode('browse');
    navProgress.parentElement.hidden = !action?.navigating;
    navNotice.textContent = defaultNavNotice;
    cancelNavigationBtn.disabled = !action?.navigating;
    updatePickerResultPanel();
    resizePickerCanvas();
    if (routeMode) fitRouteView();
    else fitPickerMap();
  }

  async function postControl(url, payload, timeoutMs, controller = new AbortController()) {
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ...payload, confirmed: true, dryRun: false }),
        signal: controller.signal,
      });
      const data = await response.json();
      if (!response.ok || data.ok !== true) {
        const error = new Error(data.error || data.message || `请求失败（HTTP ${response.status}）`);
        error.notSent = data.sent === false;
        error.stopped = data.stopped === true;
        error.stopUnconfirmed = data.stopped === false;
        error.checkRequired = data.checkRequired === true;
        if (url === '/api/nav/point' && error.notSent && window.navPreflight.lowOnly(data)) {
          error.checkRequired = true;
          error.recheckStart = true;
          error.message = window.navPreflight.describeLow(data);
        }
        throw error;
      }
      return data;
    } catch (error) {
      if (error.name === 'AbortError') throw new Error('等待后台响应超时，未自动重发请求');
      throw error;
    } finally {
      clearTimeout(timer);
    }
  }

  function controlTarget(point) {
    return {
      floorId: pickerFloor.floorId, MapID: navigationMapId(pickerFloor),
      PosX: point.posX, PosY: point.posY, PosZ: point.posZ,
    };
  }

  async function initializeRobotPose() {
    const target = selectedNavTarget;
    if (routeMode || activeAction || waypointRequest || !pickerMapImage || pickerPickingYaw || routeIssue([target], true)) return;
    const index = target.id ? waypoints.findIndex(point => point.id === target.id) : -1;
    const source = index >= 0 ? `已保存的 P${index + 1}` : '所选点';
    if (!window.confirm(`将用${source}重设机器狗定位。\n${pickerFloor.displayName} · ${targetSummary(target)}\n请核实机身中心就在此处，且高度和机头朝向一致。若有偏差，请取消后在实际位置按住鼠标向机头方向拖动。\n确认重设定位？`)) return;
    const issue = routeIssue([target], true);
    if (issue) return setPickerStatus(issue, 'error');
    setActiveAction({ navigating: false });
    setPickerStatus('正在初始化定位，请等待真机响应…', 'busy');
    try {
      const data = await postControl('/api/robot/initialpose', { ...controlTarget(target), Yaw: target.angleYaw }, 30000);
      setPickerStatus(data.message || '已提交开机定位，请核对实时位置和朝向', 'ok');
    } catch (error) {
      setPickerStatus(`开机定位失败：${error.message}`, 'error');
    } finally {
      setActiveAction(null);
    }
  }

  function checkTargetQuery() {
    if (!pickerFloor || pickerFloor.localOnly || !Number.isInteger(navigationMapId(pickerFloor))) return '';
    const params = new URLSearchParams({floorId: pickerFloor.floorId, mapId: navigationMapId(pickerFloor)});
    if (routeMode) {
      if (!selectedRoute() || routeChanged() || draftIssue() || routeLoadError) return '';
      params.set('routeId', selectedRouteId);
    } else {
      if (!selectedNavTarget || !pointInsideFloor(selectedNavTarget, pickerFloor)) return '';
      params.set('posX', selectedNavTarget.posX);
      params.set('posY', selectedNavTarget.posY);
    }
    return '?' + params.toString();
  }

  function pointLabel(id) {
    const index = waypoints.findIndex(p => p.id === id);
    return index >= 0 ? `P${index + 1}` : '目标点';
  }

  async function checkNavigation(afterRejection = false) {
    if (checkingNav || activeAction) return;
    MapView?.reconnectPose();
    checkingNav = true;
    const prefix = afterRejection === true ? '首个目标未发送。' : '';
    setPickerStatus(prefix + '只读检查任务、速度和停避障状态，不发送运动指令。', 'busy');
    updateNavTargetPanel();
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 14000);
    const query = checkTargetQuery(), routesTab = routeMode, loadId = pickerLoadId;
    const sameSelection = () => !modal.hidden && loadId === pickerLoadId && routesTab === routeMode && query === checkTargetQuery();
    try {
      const data = await window.navPreflight.check(query, controller.signal, sameSelection,
        text => setPickerStatus(prefix + text, 'busy'));
      if (!sameSelection()) return;
      const factory = window.navPreflight.factoryFeedback(data, robotPose);
      if (factory) {
        perceptionIssue = factory.issue;
        navCheckRequired = Boolean(factory.issue);
        setPickerStatus(prefix + factory.message, factory.level);
        return;
      }
      const lowOnly = data.stopped === true && window.navPreflight.lowOnly(data);
      perceptionIssue = '';
      if (data.powerIssue) perceptionIssue = '电源状态恢复后，请点「检查状态」重新采样';
      else if (data.obstacle === true) perceptionIssue = data.reason || '导航报警，请核实现场并重新检查。';
      else if (lowOnly) perceptionIssue = '请核对腿边、拖线和地面物品，处理后再检查';
      else if (data.stopped === true && !window.navPreflight.clear(data)) perceptionIssue = '感知未就绪，请排查后重新检查。';
      navCheckRequired = !window.navPreflight.clear(data);
      const distance = Number.isFinite(data.nearestM) ? `，最近距离 ${data.nearestM.toFixed(2)} 米` : '';
      const summary = data.stopped === true ? '任务空闲，速度检查通过' : '未确认导航空闲及停稳';
      const message = window.navPreflight.powerIssue(data) || (lowOnly ? window.navPreflight.describeLow(data) :
        data.message || `${summary}${distance}。${perceptionIssue || data.warning || ''}`);
      const check = !data.powerIssue && query && (data.targetCheck || (data.stopped && {
        error: '当前后台未返回目标采样，仅核对了机身状态',
      }));
      const detail = window.navPreflight.describeStops(check, routesTab ? draftIds : null,
        id => pointLabel(id ?? selectedNavTarget?.id));
      const caution = lowOnly || data.warning || check?.error || (Array.isArray(check?.points) && check.points.some(p => p?.hits > 0));
      const feedback = !navCheckRequired && !caution && afterRejection === true ? '。机身复查已通过，需重新确认执行。' : '';
      const policy = window.navPreflight.policyLabel(data) || '只读检查';
      setPickerStatus(`${prefix}${policy} · ${message}${feedback}${detail ? '。' + detail : ''}`, navCheckRequired ? 'error' : caution ? 'busy' : 'ok');
    } catch (error) {
      if (sameSelection()) {
        navCheckRequired = true;
        perceptionIssue = '';
        setPickerStatus(prefix + '未能确认导航状态，请检查连接并核实现场状态。', 'error');
      }
    } finally {
      clearTimeout(timer);
      checkingNav = false;
      updateNavTargetPanel();
    }
  }

  function cancelNavigation() {
    const run = activeAction;
    if (!run?.navigating || run.cancelling || run.stopped) return;
    // Immediately close the route locally, even if the /point response wins the race.
    run.stopReason = '用户取消导航';
    navNotice.textContent = defaultNavNotice;
    cancelNavigationBtn.disabled = true;
    navProgress.textContent = '不再发送后续点，正在请求机器狗取消导航…';
    setPickerStatus(navProgress.textContent, 'busy');
    run.cancelling = postControl('/api/nav/cancel', {}, 20000).then(data => {
      if (data.stopped !== true) {
        if (data.sent !== false || !(data.dispatchPrevented || data.continuationCancelled)) throw new Error(data.message || '真机未确认停止');
        // The server blocked a pending step. This does not prove the robot has stopped.
        navCheckRequired = true;
        run.cancelUnconfirmed = true;
        run.stopReason = data.message || (data.continuationCancelled ? '已取消后续路线' : '后台已阻止当前目标下发');
        return;
      }
      run.stopped = true;
      navCheckRequired = Boolean(data.pending || data.checkRequired);
      run.stopReason = '已确认导航空闲、速度接近零，请现场复核';
      run.controller.abort();
    }).catch(error => {
      navCheckRequired = true;
      run.cancelUnconfirmed = true;
      run.stopReason = `取消结果未确认（${error.message}）`;
      cancelNavigationBtn.disabled = false;
    }).finally(() => {
      run.cancelling = null;
      navProgress.textContent = run.stopped ? run.stopReason : `${run.stopReason}。尚未确认机器狗停止，请立即核实现场状态。`;
      setPickerStatus(navProgress.textContent, run.stopped ? 'busy' : 'error');
    });
  }

  async function startNavigation(saved = null) {
    if (routeMode !== Boolean(saved) || routeChanged() || (saved && (draftIssue() || routeLoadError))) return;
    const points = saved ? pointsInOrder(saved.waypointIds) : [selectedNavTarget];
    if (activeAction || waypointRequest || !pickerMapImage || pickerPickingYaw || !points.length || routeIssue(points)) return;
    const route = points.map(point => ({ ...point }));
    const count = route.length;
    const order = saved ? `执行路线「${saved.name}」` : '前往所选点';
    const batteryNote = window.navPreflight.batteryNotice(robotPose);
    const start = (batteryNote ? batteryNote + '\n' : '') + `起点 X ${fmtTargetNumber(robotPose.posX)}，Y ${fmtTargetNumber(robotPose.posY)}，Z ${fmtTargetNumber(robotPose.posZ)} 米`;
    const clearance = minClearanceM == null ? '请现场核实路径和转弯处净空。' :
      `地图按约 ${minClearanceM.toFixed(3)} 米的转向半径核对点位，请现场核实全程及转弯处净空。`;
    const origin = robotPose, floorLoad = pickerLoadId, selection = selectedNavTarget;
    const confirmationIssue = () => {
      if (modal.hidden || floorLoad !== pickerLoadId || routeMode !== Boolean(saved) ||
          (saved ? selectedRoute() !== saved || routeChanged() : selection !== selectedNavTarget) ||
          activeAction || waypointRequest || !pickerMapImage || pickerPickingYaw) {
        return '所选地图、目标或操作状态已变化，请取消后重新核对';
      }
      const issue = routeIssue(route);
      if (issue) return issue;
      if (Math.hypot(robotPose.posX-origin.posX, robotPose.posY-origin.posY) >= .05 ||
          Math.abs(robotPose.posZ-origin.posZ) >= .05) return '上报起点已变化，请取消后重新核对';
      return '';
    };
    const prompt = `机器狗将真实移动，在「${pickerFloor.displayName}」${order}，共 ${count} 点。\n${start}\n首个目标 ${targetSummary(route[0])}\n${clearance}\nX30 原厂停障不保证绕行。所有人员请与机器狗保持至少 2 米距离并现场监护。\n请核对起点、各点高度与周围环境，确认开始低速自主导航？`;
    if (!await window.navPreflight.confirmStart(prompt, confirmationIssue)) return;

    const issue = confirmationIssue();
    if (issue) return setPickerStatus(`${issue}，未发出导航指令。`, 'error');
    const run = { navigating: true, stopReason: '', controller: new AbortController() };
    setActiveAction(run);
    let arrived = 0, currentStep = 0;
    let routeToken = null;
    const usedTokens = new Set();
    try {
      for (const [index, point] of route.entries()) {
        currentStep = index;
        while (index > 0 && !run.stopReason && run.poseDeadline != null && performance.now() < run.poseDeadline) {
          navProgress.textContent = `已到达 ${arrived} / ${count} 点 · 等待定位更新`;
          await new Promise(resolve => setTimeout(resolve, 100));
        }
        const problem = run.stopReason || routeIssue([point]);
        if (problem) throw Object.assign(new Error(problem), { notSent: true });
        if (saved) {
          run.routeIndex = index;
          routeUI.steps.selectedIndex = index;
          renderPickerMap();
        }
        run.pendingPoint = { step: saved ? index + 1 : null, count };
        navProgress.textContent = window.navPreflight.progress(run, null);
        setPickerStatus(navProgress.textContent, 'busy');
        const data = await postControl('/api/nav/point', {
          ...controlTarget(point), AngleYaw: point.angleYaw, verifyArrival: true,
          ...(saved ? { routeId: saved.id, routeIndex: index, waypointId: point.id, routeToken } : {}),
          PointInfo: 0, Gait: 0, Speed: 1, Manner: 0, ObsMode: 0, NavMode: 1, Terrain: 0, Posture: 0,
        }, window.navPreflight.pointTimeout(robotPose), run.controller);
        run.pendingPoint = null;
        if (data.sent !== true || data.arrived !== true) {
          throw Object.assign(new Error(data.message || '真机未确认到达目标点'), {
            notSent: data.sent === false, stopped: data.stopped === true,
            stopUnconfirmed: data.stopped === false, checkRequired: true
          });
        }
        arrived++;
        if (run.stopReason) throw Object.assign(new Error(run.stopReason), { stopped: data.stopped === true });
        if (index + 1 < count) {
          const token = data.nextRouteToken;
          if (typeof token !== 'string' || !token.trim() || usedTokens.has(token)) {
            throw Object.assign(new Error('未收到下一步的有效确认凭据'), {
              stopped: data.stopped === true, checkRequired: true
            });
          }
          usedTokens.add(token);
          routeToken = token;
        }
      }
      setPickerStatus(`导航完成，真机已确认到达全部 ${count} 个点位。`, 'ok');
    } catch (error) {
      if (run.cancelling) await run.cancelling;
      run.recheckStart = error.recheckStart && arrived === 0 && !run.stopReason;
      const {reason, stopped, warning, needsCheck} = window.navPreflight.interruption(run, error);
      if (needsCheck) navCheckRequired = true;
      const result = error.notSent ? '本次目标未发送' : '不再下发后续目标';
      const label = pointLabel(route[currentStep].id);
      const prefix = saved ? `第 ${currentStep + 1} 步 ${label} · ` : `${label} · `;
      setPickerStatus(`${prefix}${reason}。已确认到达 ${arrived}/${count} 点，${result}。${warning}`, stopped ? 'busy' : 'error');
    } finally {
      setActiveAction(null);
      if (run.recheckStart) await checkNavigation(true);
      else if (run.stopped && navCheckRequired) await checkNavigation();
      (routeMode ? routeUI.status : statusEl).scrollIntoView({ block: 'nearest' });
    }
  }

  // ---------- 事件（与系统B一致） ----------
  openBtn.addEventListener('click', openMapPicker);
  closeBtn?.addEventListener('click', closeMapPicker);
  cancelBtn?.addEventListener('click', closeMapPicker);
  browseBtn?.addEventListener('click', () => setPickerMode('browse'));
  pickBtn?.addEventListener('click', () => setPickerMode('pick'));
  poseBtn.addEventListener('click', pickRobotPosition);
  savedPointsSelect.addEventListener('change', () => selectSavedWaypoint(Number(savedPointsSelect.value)));
  savePointBtn.addEventListener('click', () => editWaypoint());
  deletePointBtn.addEventListener('click', () => editWaypoint(true));
  resultEls.posZ.addEventListener('input', () => {
    if (!pickerTarget || activeAction || waypointRequest) return;
    const posZ = resultEls.posZ.valueAsNumber;
    pickerTarget.posZ = Number.isFinite(posZ) ? posZ : null;
    pickerTarget.zSource = Number.isFinite(posZ) ? '手动输入' : '待填写';
    setSelectedNavTarget(pickerTarget);
    updatePickerResultPanel(true);
  });
  fitBtn?.addEventListener('click', () => fitPickerMap());
  clearBtn?.addEventListener('click', clearPickerTarget);
  confirmTargetBtn?.addEventListener('click', confirmPickerTarget);
  clearTargetBtn?.addEventListener('click', clearNavTarget);
  initPoseBtn?.addEventListener('click', initializeRobotPose);
  sendNavBtn.addEventListener('click', () => startNavigation());
  navigateSavedBtn.addEventListener('click', () => startNavigation(selectedRoute()));
  checkNavBtn.addEventListener('click', checkNavigation);
  routeUI.pointsTab.addEventListener('click', () => switchPickerTab(false));
  routeUI.routesTab.addEventListener('click', () => switchPickerTab(true));
  routeUI.select.addEventListener('change', () => {
    if (activeAction || waypointRequest || !mayDiscardRoute()) {
      routeUI.select.value = selectedRouteId ?? '';
      return;
    }
    showRoute(Number(routeUI.select.value));
  });
  routeUI.create.addEventListener('click', () => {
    if (activeAction || waypointRequest || !mayDiscardRoute()) return;
    showRoute(null);
    routeUI.name.focus();
  });
  routeUI.name.addEventListener('input', () => {
    updateRouteControls();
    updateNavTargetPanel();
    setPickerStatus(routeChanged() ? '名称或步骤已修改，请保存路线。' : '路线与保存时一致。', '');
  });
  routeUI.point.addEventListener('change', () => {
    updateRouteControls();
    if (routeUI.add.disabled) setPickerStatus('刚加入过该点位，请先选择其他点位。', 'busy');
    else setPickerStatus('点击「加入路线」将此点追加到末尾。');
  });
  routeUI.add.addEventListener('click', () => changeStep('append'));
  routeUI.up.addEventListener('click', () => changeStep('up'));
  routeUI.down.addEventListener('click', () => changeStep('down'));
  routeUI.remove.addEventListener('click', () => changeStep('remove'));
  routeUI.steps.addEventListener('change', () => {
    updateRouteControls();
    renderPickerMap();
  });
  routeUI.save.addEventListener('click', () => writeRoute());
  routeUI.delete.addEventListener('click', () => writeRoute(true));
  routeUI.revert.addEventListener('click', () => showRoute(selectedRouteId));
  window.addEventListener('beforeunload', event => {
    if (!modal.hidden && (activeAction || waypointRequest || routeChanged())) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
  cancelNavigationBtn.addEventListener('click', cancelNavigation);
  floorSelectEl?.addEventListener('change', event => loadPickerFloor(event.target.value));

  canvasWrap.addEventListener('mousedown', event => {
    if (event.button !== 0) return;
    if (pickerMode === 'pick') {
      beginPickerYaw(event);
      return;
    }
    if (pickerMode === 'browse') {
      pickerDragging = true;
      pickerDragStart = { x: event.clientX, y: event.clientY };
      canvasWrap.style.cursor = 'grabbing';
    }
  });
  window.addEventListener('mousemove', event => {
    if (modal.hidden) return;
    if (pickerPickingYaw) {
      updatePickerYaw(event);
      return;
    }
    if (!pickerDragging || !pickerDragStart) return;
    pickerOffsetX += event.clientX - pickerDragStart.x;
    pickerOffsetY += event.clientY - pickerDragStart.y;
    pickerDragStart = { x: event.clientX, y: event.clientY };
    renderPickerMap();
  });
  window.addEventListener('mouseup', event => {
    if (modal.hidden) return;
    if (pickerPickingYaw) {
      finishPickerYaw(event);
      return;
    }
    if (canvasWrap && pickerMode === 'browse') canvasWrap.style.cursor = 'grab';
    pickerDragging = false;
    pickerDragStart = null;
  });
  canvasWrap.addEventListener('wheel', event => {
    event.preventDefault();
    if (!canvas || !pickerFloor || !pickerMapImage) return;
    const rect = canvas.getBoundingClientRect();
    const mouseX = event.clientX - rect.left;
    const mouseY = event.clientY - rect.top;
    const factor = event.deltaY < 0 ? 1.15 : 0.87;
    const nextScale = Math.max(0.05, Math.min(30, pickerScale * factor));
    pickerOffsetX = mouseX - (mouseX - pickerOffsetX) * (nextScale / pickerScale);
    pickerOffsetY = mouseY - (mouseY - pickerOffsetY) * (nextScale / pickerScale);
    pickerScale = nextScale;
    renderPickerMap();
  }, { passive: false });
  window.addEventListener('keydown', event => {
    if (event.key === 'Escape' && modal && !modal.hidden) closeMapPicker();
  });
  window.addEventListener('resize', () => {
    if (!modal.hidden) {
      resizePickerCanvas();
      centerPickerOnRobotOrFit();
    }
  });

  updateNavTargetPanel();
  updatePickerResultPanel();

  return { open: openMapPicker, close: closeMapPicker };
})();

// ==================== 迁移新增：远程遥控（来自系统B frontend，接口 /api/robot/teleop） ====================
const teleopStatus = document.getElementById('teleopStatus');

function robotMotionLabel(state) {
  return ({0:'趴下', 1:'起立中', 2:'初始站立', 3:'力控站立', 4:'踏步',
           5:'趴下中', 6:'软急停或摔倒', 16:'RL 模式'})[state] ?? (state >= 0 ? `状态 ${state}` : '未收到状态');
}

function setTeleopStatus(text, state = '') {
  if (!teleopStatus) return;
  teleopStatus.textContent = text;
  teleopStatus.style.color = state === 'error' ? '#ffb3b3' : state === 'ok' ? '#9df0bf' : '#b9e8ff';
}

async function sendTeleopCommand(command, value = -1) {
  if (window.inspectionAccess?.read_only) throw new Error('当前查看模式未开放机器人控制');
  const stop = [6, 13, 14].includes(command);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), command in teleopDefaultValues ? 1200 : 6500);
  try {
    const response = await fetch('/api/robot/teleop', {
      method: 'POST', keepalive: stop, signal: controller.signal,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ Command: command, Value: value, dryRun: false }),
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok || !data.ok || data.sent !== true || data.dryRun) {
      const code = data.teleopResult?.errorCode;
      throw new Error(data.error || (code != null ? '真机返回错误码 ' + code :
        response.ok ? '没有收到有效的真机回执' : '后台请求失败 HTTP ' + response.status));
    }
    return data;
  } catch (err) {
    if (controller.signal.aborted) throw new Error('等待回执超时，请立即核实真机状态');
    throw err;
  } finally {
    clearTimeout(timeout);
  }
}

const teleopDefaultValues = {1: 0.5, 2: 0.5, 3: 0.35, 4: 0.35, 11: 0.1, 12: 0.1};

function setupTeleopControls() {
  if (!teleopStatus) return;
  let hold = null;
  let revision = 0;
  let busy = false;

  // Retire the repeat loop before any stop request, including a second pointer's stop.
  function release() {
    if (!hold) return;
    const previous = hold;
    hold = null;
    clearTimeout(previous.timer);
    previous.button.classList.remove('holding');
    if (previous.button.hasPointerCapture?.(previous.pointerId)) {
      previous.button.releasePointerCapture(previous.pointerId);
    }
  }

  async function single(command, label, note = '') {
    const stopping = [6, 13, 14].includes(command);
    if (!stopping && (isBusy || busy || hold)) {
      setTeleopStatus('请先松开方向键，等待当前操作结束', 'error');
      return;
    }
    if (stopping) release();
    const id = ++revision;
    busy = true;
    setTeleopStatus(note + '正在请求' + label + '…', note ? 'error' : 'busy');
    try {
      await sendTeleopCommand(command);
      if (id !== revision) return;
      const hint = command === 18 ? '，踏步不等于前进' : stopping ? '，请现场核实停稳' : '，请核对真机状态';
      setTeleopStatus(note + label + '指令已应答' + hint, note ? 'error' : 'ok');
    } catch (err) {
      if (id === revision) setTeleopStatus(note + label + '未确认，' + err.message, 'error');
    } finally {
      if (id === revision) busy = false;
    }
  }

  function stopHolding(note = '') {
    if (hold) void single(6, '速度清零', note);
  }

  async function repeat(active) {
    if (active !== hold) return;
    if (isBusy || document.hidden) return stopHolding();
    const started = performance.now();
    try {
      await sendTeleopCommand(active.command, teleopDefaultValues[active.command]);
    } catch (err) {
      if (active === hold) stopHolding(active.label + '未确认，' + err.message + '。');
      return;
    }
    if (active !== hold) return;
    setTeleopStatus(active.label + '指令已应答，保持按住，松手清零', 'ok');
    // Target 4 Hz from send to send. Never queue multiple movement requests.
    active.timer = setTimeout(() => repeat(active), Math.max(0, 250 - (performance.now() - started)));
  }

  function begin(button, command, pointerId, key) {
    if (hold || busy || isBusy || document.hidden) {
      if (!hold) setTeleopStatus('当前操作还未结束，请稍后再按', 'error');
      return;
    }
    if (pointerId != null) {
      try { button.setPointerCapture(pointerId); } catch { return; }
    }
    hold = {button, command, pointerId, key, label: button.textContent.trim()};
    button.classList.add('holding');
    setTeleopStatus('按住' + hold.label + '，等待真机应答…', 'busy');
    void repeat(hold);
  }

  function pointerEnd(event) {
    if (hold && hold.pointerId === event.pointerId) stopHolding();
  }
  document.querySelectorAll('.teleop-btn[data-command]').forEach(button => {
    const command = Number(button.dataset.command);
    if (button.dataset.hold !== 'true') {
      button.addEventListener('click', () => single(command, button.textContent.trim()));
      return;
    }
    button.addEventListener('pointerdown', event => {
      if (event.button !== 0 || !event.isPrimary) return;
      event.preventDefault();
      begin(button, command, event.pointerId, null);
    });
    button.addEventListener('lostpointercapture', pointerEnd);
    button.addEventListener('contextmenu', event => event.preventDefault());
    button.addEventListener('keydown', event => {
      if (event.key !== ' ' && event.key !== 'Enter') return;
      event.preventDefault();
      if (!event.repeat) begin(button, command, null, event.key);
    });
    button.addEventListener('blur', () => {
      if (hold?.button === button && hold.key) stopHolding();
    });
  });
  window.addEventListener('pointerup', pointerEnd, true);
  window.addEventListener('pointercancel', pointerEnd, true);
  window.addEventListener('keyup', event => { if (hold?.key === event.key) stopHolding(); }, true);
  window.addEventListener('blur', () => stopHolding());
  window.addEventListener('pagehide', () => stopHolding());
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopHolding(); });
  window.addEventListener('inspection:pagechange', event => {
    if (event.detail.from === 'robot') stopHolding();
  });
}


setupTeleopControls();
window.addEventListener('inspection:pagechange', event => {
  if (event.detail.from === 'tasks') {
    micStartEpoch += 1;
    if (isRecording) {
      stopMicRecording('已离开任务中心，语音输入已结束');
    } else if (mediaStream) {
      mediaStream.getTracks().forEach(track => track.stop());
      mediaStream = null;
      workletNode?.disconnect();
      audioCtx?.close();
      workletNode = null; audioCtx = null;
      recWs?.close();
      resetMicUI(); micReady = true;
    }
  }
});
// ==================== 迁移新增脚本结束 ====================

