/* Processing pause-state visibility, canonical scheduler-capacity read, and
 * the transfer row's Retry.
 *
 * Owns three things: toggling the visibility of the pause banner and shim (static
 * markup in index.html) from app.js's processingPaused projection of the backend's durable pause state (never a setting), configuredMaxConcurrency(),
 * the one read of the universal scheduler capacity
 * (transfer_policy.max_concurrent_executions), and Retry for a transfer row --
 * its one eligibility rule (retryable) and its one action (retry) -- which
 * Downloads and Dashboard's Download Activity both use. It creates, removes or
 * relabels no other owner's markup and assigns no other owner's global.
 */
(function(){
'use strict';
const PAUSEABLE_PRESENTATION=Object.freeze(['downloading','queued','recovering','waiting_for_retry','waiting_for_provider','waiting_for_storage','waiting_for_executor']);
// The terminal presentation statuses: the backend's own set
// (transfers/presentation_repository.py _TERMINAL_PRESENTATION, held equal by
// a contract test). "failed" is not terminal there -- an operator may retry it.
const TERMINAL_PRESENTATION=Object.freeze(['completed','cancelled','deleted','consolidated']);
function presentationStatus(detail,fallback){return String(detail?.presentation_status||fallback||'').trim().toLowerCase();}
// The subset of PAUSEABLE_PRESENTATION that reflects automatic recovery in
// progress -- Retry (a user-initiated action) never shows while the
// universal transfer core is already retrying on its own.
const AUTO_RECOVERING_PRESENTATION=Object.freeze(['recovering','waiting_for_retry','waiting_for_provider','waiting_for_storage','waiting_for_executor']);
// Whether a row offers Retry: a failed transfer the core is not already
// recovering. A presentation hint only -- the server decides, and refuses
// (409) a retry it will not make (POST /torrents/{id}/retry).
function retryable(item){return item?.status==='error'&&!AUTO_RECOVERING_PRESENTATION.includes(presentationStatus(item,item.status));}
// A row's Retry, from either list: the core's own operator retry, then every
// list that shows the transfer reads it again; a refusal is said as the server said it.
async function retry(id,button){
  setButtonPending(button,true,'details.route.retrying');
  try{
    await api('POST',`/torrents/${id}/retry`);
    toast(DPI18n.t('downloads.action.retry_queued'),'success');
    loadTorrents();
    loadStats();
    loadRecent();
  }catch(e){toast(sanitizeErrorMsg(e.message),'error');}
  finally{setButtonPending(button,false);}
}
// Downloads capacity is re-measured only when the pause shim actually toggles
// (it takes table space); every statistics refresh calls this, and an
// unconditional re-measure reloaded the whole Downloads list on each one.
function syncPauseUi(){let paused=false;try{paused=processingPaused===true;}catch(_){}document.querySelector('.dp-global-pause-center')?.classList.toggle('is-visible',paused);const shim=document.querySelector('.dp-downloads-pause-shim');if(shim&&shim.classList.contains('is-visible')!==paused){shim.classList.toggle('is-visible',paused);window.DPDownloads?.scheduleCapacityCheck?.();}}
function configuredMaxConcurrency(){let data=null;try{data=settingsData;}catch(_){}const value=Number(data?.transfer_policy?.max_concurrent_executions);return Number.isFinite(value)&&value>0?Math.trunc(value):null;}
function init(){syncPauseUi();}
window.DPProcessingPresentation=Object.freeze({configuredMaxConcurrency,syncPauseUi,presentationStatus,retryable,retry,PAUSEABLE_PRESENTATION,TERMINAL_PRESENTATION});if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',init,{once:true});else init();
})();