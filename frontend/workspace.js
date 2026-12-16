'use strict';
(() => {
  const tabs = Array.from(document.querySelectorAll('[role="tab"][data-page]'));
  const pages = Array.from(document.querySelectorAll('.workspace-page'));
  const stack = document.querySelector('.page-stack');
  const scrollPositions = new Map();
  let current = 'overview';
  function allowed(tab) {
    return tab && (tab.dataset.page !== 'robot' ||
      (!document.body.classList.contains('public-view') && !document.body.classList.contains('operator-view')));
  }
  function show(name, focus = false) {
    const target = tabs.find(tab => tab.dataset.page === name);
    if (!allowed(target)) return false;
    const previous = current;
    scrollPositions.set(current, stack.scrollTop);
    current = name;
    for (const page of pages) page.hidden = page.id !== 'page-' + name;
    for (const tab of tabs) {
      const active = tab === target;
      tab.setAttribute('aria-selected', String(active));
      tab.tabIndex = active ? 0 : -1;
    }
    stack.scrollTop = scrollPositions.get(name) || 0;
    target.scrollIntoView({block:'nearest', inline:'nearest'});
    if (focus) target.focus();
    if (previous !== name) window.dispatchEvent(new CustomEvent('inspection:pagechange', {detail:{from:previous, to:name}}));
    // The map renderer measures its visible container on resize.
    requestAnimationFrame(() => window.dispatchEvent(new Event('resize')));
    return true;
  }
  for (const tab of tabs) {
    tab.addEventListener('click', () => show(tab.dataset.page));
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft','ArrowRight','Home','End'].includes(event.key)) return;
      event.preventDefault();
      const visible = tabs.filter(allowed);
      const index = visible.indexOf(tab);
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? visible.length - 1 :
        (index + (event.key === 'ArrowRight' ? 1 : -1) + visible.length) % visible.length;
      show(visible[next].dataset.page, true);
    });
  }
  for (const link of document.querySelectorAll('[data-go-page]')) {
    link.addEventListener('click', () => show(link.dataset.goPage, true));
  }
  // Read the existing live panels; do not create a second device connection.
  for (const [sourceId, targetId] of [['megaphoneStatus','homeMegaphone'],['waterTextOutput','homeWater']]) {
    const source = document.getElementById(sourceId), target = document.getElementById(targetId);
    if (!source || !target) continue;
    const update = () => { target.textContent = source.textContent; };
    new MutationObserver(update).observe(source, {childList:true, subtree:true, characterData:true});
    update();
  }
  show('overview');
})();
