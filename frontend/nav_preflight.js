'use strict';

// Both map pages share the same read-only recovery path. Never queue a
// navigation request or retry one whose outcome might be unknown.
window.navPreflight = (() => {
  const legacyReason = '机身附近有低回波，尚未连续确认净空';
  const factoryVersions = new Set(['20261216-1', '20261216-2']);

  // One request includes robot execution, status checks and both settling windows.
  // Never retry a timed-out motion request. A late reply could still indicate movement.
  function pointTimeout(pose) {
    const seconds = pose?.navTimeout;
    return Math.min(2147483647, (Math.max(60, Number.isFinite(seconds) ? seconds : 60) + 40) * 1000);
  }

  function progress(run, handoff) {
    // WS messages only describe progress. Only the matching POST response may advance a route.
    if (run.stopReason || !run.pendingPoint) return '';
    const {step, count} = run.pendingPoint;
    const label = step == null ? '单点导航' : `第 ${step} / ${count} 步`;
    if (handoff != null) {
      if (handoff.step !== step) return '';
      if (handoff.phase === 'obstacle') return label + ' · X30 报告路径有障碍，正在核实停障，等待原厂反馈。当前任务仍有效，机器狗可能自行恢复行走，请勿靠近';
      if (handoff.phase === 'arrival') return label + ' · X30 已回报成功，等待停稳并核实到达';
      if (handoff.phase === 'settling' && step > 1)
        return `已到达 ${step-1} / ${count} 点 · 复核上一步是否停稳，第 ${step} 步尚未下发`;
      return '';
    }
    const previous = step > 1 ? `已到达 ${step-1} 点 · ` : '';
    return label + ' · ' + previous + '等待真机确认';
  }

  function interruption(run, error) {
    const stopped = run.stopped === true || error.stopped === true;
    const unconfirmed = !stopped && (!error.notSent || error.stopUnconfirmed || run.cancelUnconfirmed);
    const report = !run.stopped && (error.stopped || error.checkRequired && !run.cancelUnconfirmed);
    let reason = String((report ? error.message : run.stopReason || error.message) || '导航结果未确认')
      .replace(/(?:电脑端?|后台)?已请求取消导航/, '电脑端已请求取消导航')
      .replace(/目标点的机身转向范围内检测到障碍点（([\d.]+) 米）/, '距目标点 $1 米处检测到障碍点，位于转向范围内')
      .replace(/。$/, '');
    if (stopped && !/速度接近零|已确认停稳/.test(reason))
      reason += '。已确认导航空闲、速度接近零，请现场复核';
    const warning = unconfirmed ? '尚未确认机器狗停止，请立即核实现场状态。' : '';
    return {reason, stopped, warning, needsCheck: !!(error.checkRequired || unconfirmed)};
  }

  // Native window.confirm pauses JS, including pose updates and the 5 s clock
  // comparison on return. A modal dialog keeps telemetry and cancellation live.
  function confirmStart(message, issue) {
    if (document.hidden || document.querySelector('dialog.nav-confirm')) return Promise.resolve(false);
    const box = document.createElement('dialog');
    box.className = 'nav-confirm';
    box.setAttribute('aria-labelledby', 'nav-confirm-title');
    const text = (tag, value) => {
      const node = document.createElement(tag);
      node.textContent = value;
      box.append(node);
      return node;
    };
    text('h2', '确认真机导航').id = 'nav-confirm-title';
    text('p', message);
    const hint = text('div', '');
    hint.setAttribute('role', 'status');
    const actions = text('footer', '');
    const cancel = text('button', '取消');
    const start = text('button', '确认并启动导航');
    cancel.autofocus = true;
    cancel.type = start.type = 'button';
    actions.append(cancel, start);
    document.body.append(box);
    return new Promise(resolve => {
      let confirmed = false;
      const check = () => {
        const problem = issue();
        start.disabled = Boolean(problem);
        const value = problem || '定位实时更新中。确认后将复核导航和停避障状态，通过后真机会移动。';
        if (hint.textContent !== value) hint.textContent = value;
        return !problem;
      };
      const hide = () => { if (document.hidden && box.open) box.close(); };
      box.onkeydown = e => { if (e.key === 'Escape') e.stopPropagation(); };
      cancel.onclick = () => box.close();
      start.onclick = () => {
        if (!box.open || document.hidden || !check()) return;
        confirmed = true;
        box.close();
      };
      box.onclose = () => {
        clearInterval(timer);
        document.removeEventListener('visibilitychange', hide);
        box.remove();
        resolve(confirmed && !document.hidden && !issue());
      };
      const timer = setInterval(check, 250);
      document.addEventListener('visibilitychange', hide);
      check();
      box.showModal();
    });
  }

  // Use the same limit as the active backend. Old or missing telemetry
  // must not select the former 8% test setting.
  function minimumBattery(pose) {
    return pose?.navigationMinBattery === 10 ? 10 : 20;
  }

  function batteryIssue(pose) {
    const value = pose?.electricity;
    if (!Number.isFinite(value) || value < 0 || value > 100) return '暂未收到有效电量，不能开始导航';
    const minimum = minimumBattery(pose);
    return value < minimum ? `当前电量 ${value}%，低于 ${minimum}%，请充电后再导航` : '';
  }

  function batteryNotice(pose) {
    if (batteryIssue(pose) || pose.electricity > 25) return '';
    return `电量 ${pose.electricity}%，建议先充电。低于 ${minimumBattery(pose)}% 不再发送新目标。`;
  }

  // The server can serve new JS before its Python process has restarted.
  function policyLabel(data) {
    if (data?.preflightVersion === '20261216-2') return 'X30 原厂停避障 · 停稳等待';
    if (data?.preflightVersion === '20261216-1') return 'X30 原厂停避障 · 旧后台报障即取消';
    if (data?.preflightVersion === '20261215-4') return '旧后台仍检查机身轮廓，实时距离仅提示';
    if (data?.preflightVersion === '20261215-3') return '旧后台仍按转向半径拦截，需重启电脑端巡检后台';
    return '';
  }

  function powerIssue(data) {
    if (!data || data.motionState === -1) return '';
    if (data.chargeState === 1) return '真机上报充电中，结束充电后请重新检查';
    if (data.chargeState != null && data.chargeState !== 0) return '充电状态异常，请核实现场';
    if (data.onDockState != null && data.onDockState !== 0) return '真机上报在充电座上，请核实现场';
    if (data.powerIssue === true) return data.message || '请核对电量和充电状态';
    return '';
  }

  function lowOnly(data) {
    if (usesFactoryFeedback(data) || powerIssue(data) || data.obstacle === true || data.targetPending === true) return false;
    return data.stationaryLowOnly === true ||
      (data.stationaryLowOnly == null && (data.reason || data.error) === legacyReason);
  }

  function usesFactoryFeedback(data) {
    // Never let a partial native report fall through to the legacy point-cloud checks.
    return factoryVersions.has(data?.preflightVersion) || data?.safetySource !== undefined ||
      data?.brakeMode !== undefined || data?.velocitySource !== undefined ||
      data?.stopTime !== undefined || data?.pathObstacle !== undefined;
  }

  function factoryIssue(data) {
    if (!factoryVersions.has(data?.preflightVersion) || data.safetySource !== 'x30' ||
        data.continuousCheck !== true) return '未确认 X30 原厂反馈来源，请核对后台版本并重新检查';
    if (data.pathObstacle === true) return 'X30 报告规划路径有障碍，请现场核实';
    if (data.obstacle === true) return 'X30 停避障报警，请现场核实';
    if (data.brakeMode !== 1 && data.brakeMode !== 2) return '未确认 X30 停避障模式';
    if (data.velocitySource !== 2) return '未确认 X30 使用导航模块的速度指令';
    if (!Number.isFinite(data.stopTime) || data.stopTime <= 0 || data.pathObstacle !== false)
      return 'X30 停避障反馈不完整，请重新检查';
    return '';
  }

  function clear(data) {
    // targetCheck is a read-only survey. Only a complete, healthy live status can clear a prior fault.
    return data?.ok !== false && !data?.error && !powerIssue(data) && data?.stopped === true &&
      data.obstacle === false && data.perceptionReady === true &&
      !data.reason && !data.rechecking && !data.targetPending && !data.stationaryLowOnly &&
      (!usesFactoryFeedback(data) || !factoryIssue(data));
  }

  // Both pages use one status contract. Legacy survey markers never describe native operation.
  function factoryFeedback(data, pose) {
    if (!usesFactoryFeedback(data) && !factoryVersions.has(pose?.preflightVersion)) return null;
    const mismatch = pose?.preflightVersion && pose.preflightVersion !== data?.preflightVersion;
    const stoppedIssue = data?.stopped === false && data?.perceptionReady === false && data.message;
    const issue = mismatch ? '实时定位和检查结果来自不同后台版本，请刷新页面后重新检查'
      : data?.reason || data?.error || (data?.powerIssue ? '请核对电量和充电状态' : powerIssue(data)) ||
        stoppedIssue || (data?.stopped !== true ? '未确认导航空闲及停稳，请核实现场' : factoryIssue(data)) ||
        (!clear(data) ? 'X30 保护状态尚未就绪，请重新检查' : '');
    if (issue) return {issue, message: issue, level:'error'};
    const label = data.brakeMode === 1 ? 'X30 原厂停障' : 'X30 原厂避障';
    const message = data.message || '任务空闲，已核对本体保护状态';
    return {issue:'', message: message.includes(label) ? message : label + ' · ' + message,
      level: data.warning ? 'busy' : 'ok'};
  }

  async function check(query, signal, current, onRecheck) {
    const read = async () => {
      const response = await fetch('/api/nav/status' + query, {method: 'GET', cache: 'no-store', signal});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return response.json();
    };
    let data = await read();
    // Only older backends can request a second, stationary low-return sample.
    if (!data.continuousCheck && current() && !signal.aborted && data.stopped === true && lowOnly(data) &&
        data.rechecking === true && !data.targetCheck?.error &&
        !data.targetCheck?.points?.some(p => p.hits > 0)) {
      onRecheck('发现低位测点，正在读第二组数据，不会重发目标。');
      data = await read();
    }
    return data;
  }

  function lowPosition(data) {
    const p = data.frequentLowXY;
    if (data.frequentLowFrames >= 2 && Array.isArray(p) && p.length === 2 && p.every(Number.isFinite)) return p;
    return data.isolatedBodyXYZ;
  }

  function describeLow(data) {
    const p = lowPosition(data);
    const where = Array.isArray(p) && p.length >= 2 && p.every(Number.isFinite)
      ? '机身中心向' + (p[0] >= 0 ? '前' : '后') + Math.round(Math.abs(p[0])*100) +
        ' 厘米、向' + (p[1] >= 0 ? '左' : '右') + Math.round(Math.abs(p[1])*100) + ' 厘米'
      : '机身附近';
    if (p && p === data.frequentLowXY) {
      return '共 ' + data.bodyFrames + ' 帧，' + data.lowFrames + ' 帧有低位点。最常见位置在' +
        where + '（' + data.frequentLowFrames + ' 帧）。';
    }
    const frames = Number.isInteger(data.lowFrames) && Number.isInteger(data.bodyFrames)
      ? '（' + data.lowFrames + '/' + data.bodyFrames + ' 帧）' : '';
    return where + '测到低位点' + frames + '，尚未确认净空。';
  }

  function stopMarkers(check, ids) {
    if (!check || check.error || !Array.isArray(check.points) ||
        !Number.isInteger(check.frames) || check.frames < 1 ||
        (ids && (check.points.length !== ids.length || check.points.some((p,i) => p?.id !== ids[i])))) return [];
    const seen = new Set();
    return check.points.filter(p => {
      if (!Number.isInteger(p?.hits) || p.hits < 1 || p.hits > check.frames ||
          ![p.obstacleX,p.obstacleY,p.posX,p.posY,p.nearestM].every(Number.isFinite)) return false;
      const key = [p.obstacleX,p.obstacleY].join(',');
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    }).slice(0,4);
  }

  function describeStops(check, ids, label) {
    if (!check) return '';
    if (check.error) return '停车点未核实，' + check.error;
    const {points, frames} = check;
    if (!Number.isInteger(frames) || frames < 1 || !Array.isArray(points) || !points.length ||
        points.some(p => !Number.isInteger(p?.hits) || p.hits < 0 || p.hits > frames)) {
      return '停车点采样不完整，请重新检查';
    }
    if (ids && (points.length !== ids.length || points.some((p,i) => p.id !== ids[i]))) {
      return '路线已变更，请重新加载后检查';
    }
    const rows = [...new Map(points.map(p => [p.id,p])).values()];
    const hits = rows.filter(p => p.hits > 0);
    const show = rows.length <= 4 ? rows : hits;
    if (!show.length) return '各停车点 ' + frames + ' 帧内未见近障';
    const counts = show.slice(0,4).map(p => {
      const count = label(p.id) + ' ' + p.hits + '/' + frames;
      if (!p.hits || !Number.isFinite(p.nearestM)) return count;
      const dx = p.obstacleX - p.posX, dy = p.obstacleY - p.posY;
      const sector = (Math.round(Math.atan2(dy, dx) * 4 / Math.PI) + 8) % 8;
      const direction = Number.isFinite(sector) && (dx || dy) ?
        ['右', '右上', '上', '左上', '左', '左下', '下', '右下'][sector] : '';
      return count + '（' + (direction ? '图上' + direction + '方，' : '') + '距点中心 ' + p.nearestM.toFixed(3) + ' 米）';
    });
    if (show.length > 4) counts.push('另有 ' + (show.length-4) + ' 个点');
    return '停车点周边测点（仅提示）· ' + counts.join('，');
  }

  return {lowOnly, clear, check, describeLow, lowPosition, powerIssue, describeStops, confirmStart,
    stopMarkers, batteryIssue, batteryNotice, policyLabel, factoryFeedback, pointTimeout, progress, interruption};
})();
