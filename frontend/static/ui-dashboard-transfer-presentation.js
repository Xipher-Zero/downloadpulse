/* Dashboard Recent Activity transfer presentation owner.
 *
 * Source/host-icon mapping and markup are owned by the neutral
 * window.DPTransferSourcePresentation (DP 1.0.12 canonical flattening) --
 * Downloads consumes the same owner directly; neither duplicates the
 * host/source mapping.
 */
(function(){
'use strict';
// The one canonical pause-eligible presentation-status set is owned by
// ui-processing-presentation.js, a required explicit dependency that loads
// before this file (see index.html) -- there is no fallback copy here. A
// missing owner is a visible load-order bug, not something to paper over
// with a second definition.
const PAUSEABLE_PRESENTATION=new Set(window.DPProcessingPresentation.PAUSEABLE_PRESENTATION);
function sourceSlot(identity,options){return window.DPTransferSourcePresentation?.sourceSlot?.(identity,options)||'';}
/* The transfer-level candidate control is the interactive common-source group
   launcher owned by ui-group-candidates.js (DPGroupCandidates.launcherMarkup),
   rendered only when common_candidate_count > 1. Dashboard Recent Items and
   Downloads invoke the SAME shared owner; neither implements group semantics. */
function groupLauncherMarkup(item){return (window.DPGroupCandidates&&typeof window.DPGroupCandidates.launcherMarkup==='function')?window.DPGroupCandidates.launcherMarkup(item,'compact','dashboard_recent'):'';}
/* Torrent/magnet file-selection glyph-only chip (DP 1.0.12 Workstream B),
   owned by ui-file-selection.js -- never a second implementation. Renders in
   the same provider-meta slot as the Candidates launcher; the two never
   coexist for a given transfer (§6.10), so no arbitration logic exists here. */
function fileSelectionChipMarkup(item){return (window.DPFileSelection&&typeof window.DPFileSelection.chipMarkup==='function')?window.DPFileSelection.chipMarkup(item):'';}
// The last answer drawn, so a language change draws it again in the new words
// (no request: the rows are the same rows).
let lastRecent=null;
async function renderRecent(){
 try{
  const recentLimit=typeof dashboardRecentLimit==='function'?dashboardRecentLimit():6; if(typeof _dashboardRecentFitLimit!=='undefined')_dashboardRecentFitLimit=recentLimit;
  // Where no whole row fits (a handheld's limit of 0) none is drawn; one is still asked for, to know whether any exist.
  // Operational activity first (order=activity): the transfers actively downloading, then the
  // queue in its order, then the history -- selected by the server before the limit, never here.
  const response=await api('GET',`/torrents?limit=${Math.max(1,recentLimit)}&order=activity`);
  return paintRecent(response,recentLimit);
 }catch(error){console.error(error); document.dispatchEvent(new CustomEvent('downloadpulse:dashboard-recent-rendered')); return null;}
}
/* A press on Recent keeps the rows it landed on until it is let go: a row redrawn
   between press and release takes the press's click with it (its Details, its action),
   so an answer drawn meanwhile waits, the newest only, and is drawn once the press ends,
   after the click it makes -- as Downloads holds its own rows (ui-downloads.js). */
let recentPressed=false,heldRecent=null;
function releaseRecentPress(){if(!recentPressed)return;recentPressed=false;requestAnimationFrame(()=>{if(recentPressed||!heldRecent)return;const held=heldRecent;heldRecent=null;paintRecent(held.response,held.recentLimit);});}
document.getElementById('dash-tbody')?.addEventListener('pointerdown',()=>{recentPressed=true;},true);
['pointerup','pointercancel'].forEach(type=>window.addEventListener(type,releaseRecentPress,true));
window.addEventListener('blur',releaseRecentPress);
function paintRecent(response,recentLimit){
  if(recentPressed){heldRecent={response,recentLimit};return response;}
  heldRecent=null;
  const keepFocus=holdRecentFocus();
  try{return drawRecent(response,recentLimit);}finally{keepFocus();}
}
/* Rows drawn again -- a refresh or a language change -- keep the keyboard where it was: focus on a
   row's control goes back to the same control, found by its row's transfer and its action
   (data-dp-click; the files chevron has none), never by its words -- or, gone, to its row, else the
   list. An owner that placed focus in the new rows itself keeps it there. */
function holdRecentFocus(){
  const body=document.getElementById('dash-tbody'),active=document.activeElement;
  if(!body||!active||!body.contains(active))return()=>{};
  const row=active.closest('tr[data-torrent-id]'),action=active.getAttribute('data-dp-click'),chevron=active.matches('.dp-files-toggle');
  return()=>{
    if(document.activeElement&&document.activeElement!==document.body)return;
    const again=row?body.querySelector(`tr[data-torrent-id="${CSS.escape(row.dataset.torrentId)}"]`):null;
    const same=again&&(chevron?again.querySelector('.dp-files-toggle'):action&&Array.from(again.querySelectorAll('[data-dp-click]')).find(node=>node.getAttribute('data-dp-click')===action));
    const target=same||again||document.getElementById('dash-activity-card');
    if(target){if(!target.matches('button,a,[tabindex]'))target.tabIndex=-1;target.focus({preventScroll:true});}
  };
}
function drawRecent(response,recentLimit){
  const items=recentLimit===0?[]:Array.isArray(response?.items)?response.items:[],body=document.getElementById('dash-tbody'); if(!body)return response;
  lastRecent={response,recentLimit};
  const T=(key,values)=>DPI18n.t(key,values);
  const count=document.getElementById('dash-activity-count');
  if(count)count.removeAttribute('data-i18n');   // index.html's first-paint words; this owner's from here
  const operable=window.downloadPulseAuth?.can('transfers.operate')===true;
  if(!items.length&&recentLimit===0&&Array.isArray(response?.items)&&response.items.length){body.innerHTML=''; if(count)count.textContent=T('dashboard.activity.shown',{count:0}); document.dispatchEvent(new CustomEvent('downloadpulse:dashboard-recent-rendered')); return response;}
  if(!items.length){body.innerHTML=`<tr><td colspan="${operable?6:5}"><div class="empty"><div class="empty-icon" aria-hidden="true"></div>${esc(T('dashboard.activity.empty'))}</div></td></tr>`; if(count)count.textContent=T('dashboard.activity.none'); document.dispatchEvent(new CustomEvent('downloadpulse:dashboard-recent-rendered')); return response;}
  if(count)count.textContent=T('dashboard.activity.shown',{count:items.length});
  const pause=esc(T('transfer.action.pause')),resume=esc(T('transfer.action.resume')),pauseTip=esc(T('transfer.action.pause_tooltip')),resumeTip=esc(T('transfer.action.resume_tooltip')),unnamed=esc(T('transfer.unnamed'));
  // Stop: the row's Pause where the server says pausing it now discards its progress (pause_discards_progress).
  const stop=esc(T('transfer.action.stop')),stopTip=esc(T('transfer.action.stop_tooltip'));
  // Restart: the row's Resume where a Stop discarded its progress (resume_restarts); the same action, at once.
  const restart=esc(T('transfer.action.restart')),restartTip=esc(T('transfer.action.restart_tooltip'));
  // Retry is Downloads' own: the shared owner's eligibility and action (DPProcessingPresentation), the same icon and words.
  const retry=esc(T('transfer.action.retry')),retryTip=esc(T('transfer.action.retry_tooltip'));
  body.innerHTML=items.map(t=>{const pct=t.progress!=null?Math.round(t.progress):0,presentation=window.DPProcessingPresentation.presentationStatus(t,t.status),show=pct>0&&presentation!=='completed'&&presentation!=='consolidated'&&presentation!=='deleted',dn=transferTitle(t),summary=progressSummary(t,presentation); return `<tr data-torrent-id="${t.id}" data-status="${esc(t.status)}" data-presentation-status="${esc(presentation)}" data-dp-click="openRow" style="cursor:pointer"><td>${summary.value}${transferNameLine(t,`<div class="t-name" data-tooltip="${esc(dn)||''}">${esc(dn)||unnamed}</div>`)}<div class="dash-row-bar-slot" aria-hidden="true"><div class="dash-row-bar${show?'':' is-empty'}"><div class="dash-row-bar-fill" style="width:${Math.max(0,Math.min(100,pct))}%;background:var(--blue)"></div></div>${summary.track}</div><div class="dp-transfer-provider-meta"><span class="dp-transfer-meta-main">${statusGlyph(transferDisplayStatus(t),t)}${sourceSlot(t.current_source_identity,{providerId:providerChipId(t)})}${providerChip(t,'dashboard_recent')}${fileSelectionChipMarkup(t)}${groupLauncherMarkup(t)}</span><span class="dp-recent-size">${fmtSize(t.size_bytes)}</span></div></td><td data-role="transfer-status">${badge(transferDisplayStatus(t),t)}</td><td data-role="transfer-progress">${progress(t.progress,presentation,t.active_execution_progress,t.active_execution_basis,t.acquisition_eta??null,t.acquisition_bytes_per_second??null)}</td><td class="sz">${fmtSize(t.size_bytes)}</td><td class="sz">${window.downloadsDateMarkup(t.created_at)}</td>${operable?`<td data-dp-stop="click"><div class="actions">${PAUSEABLE_PRESENTATION.has(presentation)&&t.pause_discards_progress===true?`<button class="btn btn-blue btn-sm" data-default-label="${stop}" data-dp-click="stopT" data-tooltip="${stopTip}">${window.DPIcons.iconLabel('stop',T('transfer.action.stop'))}</button>`:PAUSEABLE_PRESENTATION.has(presentation)?`<button class="btn btn-blue btn-sm" data-default-label="${pause}" data-dp-click="pauseT" data-tooltip="${pauseTip}">${window.DPIcons.iconLabel('pause',T('transfer.action.pause'))}</button>`:''}${presentation==='paused'&&t.resume_restarts===true?`<button class="btn btn-blue btn-sm" data-default-label="${restart}" data-dp-click="resumeT" data-dp-restart="true" data-tooltip="${restartTip}">${window.DPIcons.iconLabel('refresh',T('transfer.action.restart'))}</button>`:presentation==='paused'?`<button class="btn btn-blue btn-sm" data-default-label="${resume}" data-dp-click="resumeT" data-tooltip="${resumeTip}">${window.DPIcons.iconLabel('play',T('transfer.action.resume'))}</button>`:''}${window.DPProcessingPresentation.retryable(t)?`<button class="btn btn-blue btn-sm" data-default-label="${retry}" data-dp-click="retryT" data-tooltip="${retryTip}">${window.DPIcons.iconLabel('refresh',T('transfer.action.retry'))}</button>`:''}</div></td>`:''}</tr>`;}).join('');
  fitTransferSummaryLines();
  requestAnimationFrame(()=>{if(!document.getElementById('view-dashboard')?.classList.contains('active'))return; const fitted=typeof dashboardRecentLimit==='function'?dashboardRecentLimit():recentLimit; if(typeof _dashboardRecentFitLimit!=='undefined'&&fitted!==_dashboardRecentFitLimit){_dashboardRecentFitLimit=fitted; if(typeof loadRecent==='function')loadRecent().catch(()=>{});}});
  document.dispatchEvent(new CustomEvent('downloadpulse:dashboard-recent-rendered')); return response;
}
// A language change draws the same rows in the new words.
document.addEventListener('downloadpulse:locale-changed',()=>{if(lastRecent)paintRecent(lastRecent.response,lastRecent.recentLimit);});
/* A row opens its Details unless the press is on one of its own controls
   (dpIsInteractiveRowTarget) or is a tap the tooltip owner took to show a
   status's explanation (data-tooltip-touch, its click cancelled); Pause,
   Resume and Retry stop their click at the button, as their cell does, so the
   row never also opens. Dispatched by this owner from its list (ui-actions.js). */
const rowTransferId=el=>Number(el.closest('tr[data-torrent-id]').dataset.torrentId);
window.DPActions.delegate(document.getElementById('dash-tbody'), 'click', {
  openRow: (el, event) => { if (!event.defaultPrevented && !window.dpIsInteractiveRowTarget(event.target)) window.showDetail(rowTransferId(el)); },
  pauseT: (el, event) => { event.stopPropagation(); pauseT(rowTransferId(el), el); },
  stopT: (el, event) => { event.stopPropagation(); stopT(rowTransferId(el), el); },
  resumeT: (el, event) => { event.stopPropagation(); resumeT(rowTransferId(el), el); },
  retryT: (el, event) => { event.stopPropagation(); window.DPProcessingPresentation.retry(rowTransferId(el), el); },
});
/* Download Activity's contextual Help: the Settings help chip
   (DPSettingsPage.helpChip, the one emitter) in the header's control group,
   opening the status words (DPSettingsHelp topic 'download-status'). The
   header's right side is otherwise empty, so it moves nothing. Its tooltip is
   its name, said again with it on a language change. Mounted once every
   deferred owner has run (DOMContentLoaded: DPSettingsPage loads after this
   file). */
function mountStatusHelp(){
  const group=document.querySelector('#dash-activity-card > .card-header')?.lastElementChild;
  const markup=window.DPSettingsPage?.helpChip?.('download-status','dashboard.activity.title');
  if(!group||!markup||group.querySelector('[data-settings-help]'))return;
  group.insertAdjacentHTML('afterbegin',markup);
  const chip=group.firstElementChild;
  chip.dataset.i18nAttr+=';data-tooltip:settings.help_chip';
  chip.addEventListener('click',()=>window.DPSettingsHelp?.open('download-status'));
}
document.addEventListener('DOMContentLoaded',mountStatusHelp,{once:true});
try{if(typeof window.__dpRegisterRecentRenderer==='function')window.__dpRegisterRecentRenderer(renderRecent);}catch(_){}
})();
