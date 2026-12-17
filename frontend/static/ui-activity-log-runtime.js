/* Activity Log behavior and render owner.
 *
 * The only implementation of loading, server-side filtering (the applied
 * filters, their panel and Clear Filters), page navigation and rendering for
 * #view-events. The search box and its request
 * identity belong to the shared search lifecycle (DPSearch, ui-search.js), as
 * on Downloads. The control markup is
 * static in index.html; this module binds it once and renders only into
 * #event-list and #dp-activity-pagination. It exposes
 * its own API (DPActivityLog) and assigns no other owner's global. app.js
 * calls DPActivityLog.load() on navigation.
 *
 * The browser holds exactly one page of the durable event journal. Pages are
 * navigated by the server's cursors within one frozen snapshot (the first
 * page's): Next walks older (before), Previous to the newer neighbour (after),
 * First back to that snapshot's newest page and Last straight to its final page
 * (the server's one bounded count says which page that is, or why it cannot).
 * The shared DP pager (DPPager) presents them; this owner keeps the snapshot,
 * cursors and page number -- and the time window's cutoff the first page
 * reported (window_start), so every page filters by the same window as the
 * snapshot it shares. Any filter change, Refresh, "Show newest events" or
 * navigation back to the page starts a new investigation at the newest event.
 * The page size is the Settings value activity_log_page_size; it is not a
 * control on this page.
 *
 * Auto Refresh (#ev-live) is on unless the operator switched it off: the choice
 * lasts for the browser tab's session (sessionStorage) -- through other views,
 * reloads and any time the tab is in the background -- and a new tab session
 * starts on again; it is nothing the server keeps. On, it follows the journal
 * through the application's
 * one live stream (app.js forwards activity_journal_changed as
 * downloadpulse:activity-journal-changed, a hint carrying only the newest
 * committed id): while the newest page is shown from its top, a burst of hints
 * is coalesced into ONE ordinary new investigation at the newest event -- the
 * same request Refresh makes, through the same search identity, filters and
 * page size -- so a row only ever comes from the journal. An older page, or a
 * newest page read below its top, is never replaced: "Show newest events" says
 * newer events exist. A reconnected stream is caught up from the journal, and
 * while the stream is down the switch says so instead of claiming to be live.
 *
 * Two views of the same journal, switched in the filter row (#ev-view) and
 * kept for the tab session like Auto Refresh: Everything (each event, the
 * default) and By item (view=grouped): one group per transfer -- its id, never
 * its name -- headed by its current title, in the order of its newest
 * matching event, with every event that names no transfer between them as
 * itself. The same filters, search, snapshot, pager and Auto Refresh apply;
 * By item pages are reached from the newest only (no Last; Previous asks
 * again with the cursor that page was asked with). A group's events are
 * fetched only when it is opened -- its transfer's whole history in the
 * snapshot (transfer=<id>), "Load older" page by page, the events the search
 * or filters match marked -- and are held only while it is open: no group is
 * fetched ahead, polled or cached. A newer investigation never refetches an
 * open group; where the group has newer matching events, "Newer events"
 * reloads it when asked.
 */
(function(){
'use strict';
const PAGE_SIZES=[50,100,250],DEFAULT_PAGE_SIZE=100;
// Every word here is the catalog's (activity.*), said when drawn; an event's own message is the server's.
const T=(key,values)=>window.DPI18n.t(key,values);
const CATEGORIES=new Set(['transfer','routing','resource','selection','consolidation','execution','recovery','storage','extraction','input','integration','configuration','administration']);
let search=null,bound=false;
// The answer the page shown came from: its investigation's cursor, the request
// that was answered and the page it is -- set only when an answer is accepted,
// never by a request still under way or one that failed (DPWindowState).
let answered=null;
// The events whose details the operator has open, by id: every drawing of the
// page draws them open -- an Auto Refresh, a language change, a restored
// window -- until closed. A new filter or search starts with none.
let opened=new Set();
// The view (By item: 'grouped'; Everything: 'events'), the tab session's choice: Everything unless By item was chosen.
const VIEW_CHOICE='dp-activity-view';
function chosenView(){try{return sessionStorage.getItem(VIEW_CHOICE)==='grouped'?'grouped':'events';}catch(_){return 'events';}}
function chooseView(value){try{sessionStorage.setItem(VIEW_CHOICE,value);}catch(_){}}
let view=chosenView();
// By item: the groups open, by transfer id -- every drawing draws them open, as
// `opened` -- and what each open group shows: its transfer's history within one
// snapshot ({snapshot, items, before, more, matched, loading, failed}), dropped
// when it closes or a new investigation is asked for. The `before` each By item
// page was asked with (trail[page - 1]), so Previous can ask for it again.
let expanded=new Set();const histories=new Map();let trail=[];
// The search the page shown was answered for (its matches are marked in an open group).
let shownQuery='';
let cursor={snapshot:null,windowStart:null},request={},nav=null,pending=false;
// Auto Refresh: on/off, a coalescing timer, a hint that arrived while a request
// was in flight (dirty), the newest id last hinted, and the investigation a
// newer-events probe belongs to.
const COALESCE_MS=750,TOP_SLACK=4;
let live=false,timer=null,dirty=false,hinted=null,investigation=0;
// The operator's Auto Refresh choice for this tab session: on unless switched off (storage unavailable: on).
const LIVE_CHOICE='dp-activity-auto-refresh';
function chosen(){try{return sessionStorage.getItem(LIVE_CHOICE)!=='off';}catch(_){return true;}}
function choose(on){try{sessionStorage.setItem(LIVE_CHOICE,on?'on':'off');}catch(_){}}
// ── Handheld header (below 780px only; from 780px nothing here applies) ──
// The card header stays one row: the artwork, the title over the hint, Auto
// Refresh and Refresh. Where the row is short it gives way in one order, decided
// on the drawn lines (fitHeader): the copy first -- the title and the hint each
// the longest of their wordings drawn whole, the hint none at all where even
// its shortest is not -- then Refresh keeps only its glyph (its name and tooltip
// stay), then Auto Refresh leaves the row; each step only where the title would
// otherwise be shorter than "Activity" (an intelligible title before an optional
// hint, "Logs" only where nothing longer fits even then). While Auto Refresh is out of the row it is on, whatever the
// session's choice, which it never writes; back in the row, that choice holds.
const HANDHELD=window.matchMedia('(max-width: 779px)');
// The title's and the hint's wordings, longest first (separate translations, never truncations).
const TITLES=()=>['activity.title','activity.title_short','activity.title_shorter','activity.title_shortest'].map(key=>T(key)),HINTS=()=>['activity.subtitle','activity.subtitle_short','activity.subtitle_shortest'].map(key=>T(key));
const ARRANGEMENTS=[[],['icon'],['quiet'],['quiet','icon']];   // icon: Refresh is its glyph; quiet: Auto Refresh is out of the row
let liveHidden=false;
// Whether Auto Refresh follows the journal on this page: the session's choice, or on while out of the row.
function wanted(){return chosen()||liveHidden;}
function setLiveHidden(hidden){if(hidden===liveHidden)return;liveHidden=hidden;if(!active())return;live=wanted();stopFollowing();syncLive();if(live)catchUp();}
// A wording drawn in place of the line's own text (ui-activity-log-page.css), which stays its text; '' draws none.
function word(line,text,own){if(text===own)delete line.dataset.dpCopy;else line.dataset.dpCopy=text;return line.scrollWidth<=line.clientWidth;}
function fitHeader(){const header=document.querySelector('#view-events > .dp-activity-card > .card-header'),heading=header?.querySelector('.dp-activity-heading'),hint=header?.querySelector('.dp-activity-subtitle');if(!heading||!hint)return;
if(!HANDHELD.matches){delete header.dataset.dpFit;delete heading.dataset.dpCopy;delete hint.dataset.dpCopy;setLiveHidden(false);return;}
if(!header.clientWidth)return;
const arrange=tokens=>{if(tokens.length)header.dataset.dpFit=tokens.join(' ');else delete header.dataset.dpFit;};
const titles=TITLES(),hints=HINTS();
const tokens=ARRANGEMENTS.find(each=>{arrange(each);return word(heading,titles[2],titles[0]);})||ARRANGEMENTS.at(-1);
arrange(tokens);
if(!titles.some(text=>word(heading,text,titles[0])))word(heading,titles.at(-1),titles[0]);
if(!hints.some(text=>word(hint,text,hints[0])))hint.dataset.dpCopy='';
setLiveHidden(tokens.includes('quiet'));}
function controls(){const search=document.getElementById('ev-search'),filter=document.getElementById('ev-filter'),label=document.getElementById('ev-filter-label'),applied=document.getElementById('ev-filter-applied'),panel=document.getElementById('ev-filter-panel'),pagination=document.getElementById('dp-activity-pagination'),info=document.getElementById('dp-activity-page-info'),pager=document.getElementById('dp-activity-page-btns'),newest=document.getElementById('ev-newest');return search&&filter&&label&&applied&&panel?{search,filter,label,applied,panel,pagination,info,pager,newest}:null;}
// ── Filters ──
// The applied filters are the only values a request reads: Available history,
// All and All until the operator applies another combination. The panel's
// radios (index.html, the one list of options, labels and values) are a draft
// of them while it is open -- set from the applied filters whenever it opens or
// closes, read once by Apply, never by a request, Auto Refresh or the pager.
const FILTERS=Object.freeze(['timeframe','level','category']),DEFAULT_FILTERS=Object.freeze({timeframe:'all',level:'',category:''});
let applied=DEFAULT_FILTERS;
const restricted=()=>FILTERS.some(key=>applied[key]!==DEFAULT_FILTERS[key]);
function filters(text){return Boolean(text||restricted());}
const group=(c,key)=>c.panel.querySelector(`fieldset[data-filter="${key}"]`);
const radios=(c,key)=>Array.from(group(c,key)?.querySelectorAll('input[type="radio"]')||[]);
function setDraft(c,values){for(const key of FILTERS)for(const radio of radios(c,key))radio.checked=radio.value===values[key];}
function draft(c){return Object.freeze(Object.fromEntries(FILTERS.map(key=>[key,radios(c,key).find(radio=>radio.checked)?.value??DEFAULT_FILTERS[key]])));}
// The applied restrictions in the panel's own words, in its column order:
// "Time Window: Last hour · Severity: Error". Columns at their defaults restrict nothing.
function restrictions(c){return FILTERS.filter(key=>applied[key]!==DEFAULT_FILTERS[key]).map(key=>{const option=radios(c,key).find(radio=>radio.value===applied[key]);return T('activity.filter.restriction',{name:group(c,key).querySelector('legend').textContent.trim(),value:option?.closest('label')?.textContent.trim()||applied[key]});}).join(' · ');}
// One control, two functions: with the defaults applied it opens the panel
// (Filter Results); with any other combination applied it clears it (Clear
// Filters), and its DP tooltip and description name what is applied.
function syncFilter(c){const t=c.filter,clear=restricted(),own=(t.getAttribute('aria-describedby')||'').split(/\s+/).filter(id=>id&&id!==c.applied.id);
t.dataset.state=clear?'clear':'filter';
// Below 780px the same control reads Filter or Clear; from 780px, Filter Results or Clear Filters.
c.label.removeAttribute('data-i18n');   // index.html's first-paint words; this owner's from here
c.label.textContent=T(HANDHELD.matches?(clear?'activity.filter.clear_short':'activity.filter.open_short'):(clear?'activity.filter.clear':'activity.filter.open'));
if(clear){const text=restrictions(c);c.applied.textContent=text;t.dataset.tooltip=T('activity.filter.clear_tooltip',{applied:text});t.setAttribute('aria-describedby',[c.applied.id,...own].join(' '));t.removeAttribute('popovertarget');t.removeAttribute('aria-haspopup');t.removeAttribute('aria-expanded');}
else{c.applied.textContent='';t.removeAttribute('data-tooltip');if(own.length)t.setAttribute('aria-describedby',own.join(' '));else t.removeAttribute('aria-describedby');t.setAttribute('popovertarget',c.panel.id);t.setAttribute('aria-haspopup','dialog');t.setAttribute('aria-expanded',String(c.panel.matches(':popover-open')));}}
// The applied filters become ``next`` (one new investigation, if they changed).
function applyFilters(c,next){if(FILTERS.every(key=>next[key]===applied[key]))return;applied=next;syncFilter(c);changed(c);}
// The panel opens below the control, its right edge on the control's (above it
// where there is more room), inside the window; its columns scroll, its actions stay.
const EDGE=8,GAP=6;
function place(c){const p=c.panel;if(!p.matches(':popover-open'))return;const box=c.filter.getBoundingClientRect(),vw=document.documentElement.clientWidth,vh=document.documentElement.clientHeight;
p.style.maxHeight='';p.style.left=`${EDGE}px`;p.style.top=`${EDGE}px`;const size=p.getBoundingClientRect();
const below=vh-box.bottom-GAP-EDGE,above=box.top-GAP-EDGE,up=size.height>below&&above>below,room=Math.max(0,up?above:below);
p.style.maxHeight=`${room}px`;const height=Math.min(size.height,room);
p.style.left=`${Math.max(EDGE,Math.min(box.right-size.width,vw-EDGE-size.width))}px`;p.style.top=`${up?box.top-GAP-height:box.bottom+GAP}px`;}
// Opened while its view still slides, the panel follows its control each drawn
// frame until the slide ends, so it is never left where the control was.
function follow(c){if(!c.panel.matches(':popover-open'))return;place(c);if(document.getElementById('content')?.classList.contains('dp-motion-surface'))requestAnimationFrame(()=>follow(c));}
function pageSize(){let value=DEFAULT_PAGE_SIZE;try{value=Number(settingsData?.activity_log_page_size);}catch(_){}return PAGE_SIZES.includes(value)?value:DEFAULT_PAGE_SIZE;}
// nav: the accepted page -- {page, first, oldest, following, pages, lastUnavailable}.
// lastUnavailable is why Last cannot be used, as a condition, never as words: null,
// {condition:'unproven'} (the search has not read every event) or {served} (the
// server's own refusal); the pager says it in the page's language when it is drawn.
function unavailableWords(value){if(!value)return '';return value.condition==='unproven'?T('activity.last_page_unproven'):String(value.served||'');}
function restart(){cursor={snapshot:null,windowStart:null};request={};nav=null;answered=null;investigation++;}
// One page request within the snapshot; ``page`` is resolved from the accepted answer.
// A page turn answers at once: it slides to its destination before that page is
// fetched, drawn as a placeholder (or, already answered, as itself), and the
// answer crossfades into it (ui-motion.js). Nothing else slides.
let turn=null;// {request, source, motion, shown, paint, ended}
function go(target){if(pending||!nav)return;request=target;const from=nav.page;
// Where it lands, as far as is known now. Last is the server's own page when the count is known; otherwise the next page
// when it is the final one, or -- several pages on, how many is not yet known -- the far end (the longest travel).
const to=target.kind==='next'?from+1:target.kind==='previous'?from-1:target.kind==='first'?1:nav.pages||(nav.following>1?from+4:from+1);
// Any page but the last is a full page; the last one's rows are not known until it is read.
const full=target.kind==='previous'||target.kind==='first'||(target.kind==='next'&&nav.following>1);
endTurn(turn);if(to!==from&&window.DPMotion)beginTurn(target,to-from,full?pageSize():null);void fetchPage();}
function beginTurn(target,distance,rows){const list=document.getElementById('event-list');if(!list)return;const t={request:target,source:Array.from(list.childNodes),motion:null,shown:false,paint:null,ended:false};turn=t;
t.motion=window.DPMotion.slide({element:list,axis:'x',direction:Math.sign(distance),distance:Math.abs(distance)},()=>{if(t.ended&&!t.paint)return;if(t.paint)t.paint();else{placeholder(list,rows);t.shown=true;}});}
// The turn is over without its page being shown here; a slide not yet begun is skipped.
function endTurn(t){if(!t||t.ended)return;t.ended=true;if(turn===t)turn=null;if(!t.shown)t.motion?.skip();}
// Rows shaped like events, nothing in them: as many as the destination holds
// when that is known (never more than the list shows at once), else a modest
// share of the list -- each the height of a row on screen.
function placeholder(list,rows){const height=list.querySelector('.dp-activity-row')?.getBoundingClientRect().height||52;const fits=Math.max(1,Math.ceil(list.clientHeight/height));
const block=document.createElement('div');block.className='dp-activity-placeholder';block.dataset.dpPlaceholder=rows?String(rows):'';block.setAttribute('aria-hidden','true');
block.innerHTML=`<div class="dp-activity-placeholder-row dp-page-placeholder-row" style="height:${Math.round(height)}px"><span class="dp-ph dp-ph--dot"></span><div class="dp-activity-copy"><span class="dp-ph dp-ph--line"></span><span class="dp-ph dp-ph--sub"></span></div><span class="dp-ph dp-ph--time"></span></div>`.repeat(rows?Math.min(rows,fits):Math.ceil(fits/2));
list.scrollTop=0;list.replaceChildren(block);}
// Whatever replaces a placeholder on screen crossfades into it -- a placeholder, never the
// still copy of one an earlier answer is still crossfading out (that is not a page to replace).
function replace(commit){const list=document.getElementById('event-list'),block=list?.querySelector(':scope > .dp-activity-placeholder:not(.dp-motion-still)');
if(block&&window.DPMotion)window.DPMotion.resolve({region:block,host:list,content:()=>Array.from(list.children).filter(node=>!node.classList.contains('dp-motion-still'))},commit);else commit();}
const ACTIONS=Object.freeze({first:()=>go({kind:'first'}),previous:()=>go({kind:'previous',...(view==='grouped'?{before:trail[nav.page-2]??null}:{after:nav.first})}),next:()=>go({kind:'next',before:nav.oldest}),last:()=>go({kind:'last'})});
function changed(c){opened=new Set();expanded=new Set();histories.clear();restart();void fetchPage();}
// Everything or By item: a new investigation with the same filters and search, open groups kept.
function syncView(){for(const button of document.querySelectorAll('#ev-view [data-view]')){const on=button.dataset.view===view;button.classList.toggle('is-active',on);button.setAttribute('aria-pressed',String(on));}}
function setView(next){if(next!==view&&(next==='events'||next==='grouped')){view=next;chooseView(next);syncView();histories.clear();restart();void fetchPage();}}
function bind(){const c=controls();if(!c||bound)return c;bound=true;
search=window.DPSearch.attach({input:c.search,noun:'events',onCommit:()=>changed(c)});
// Clear Filters: the defaults at once, Search untouched. (Filter Results opens the panel through popovertarget.)
c.filter.addEventListener('click',event=>{if(!restricted())return;event.preventDefault();applyFilters(c,DEFAULT_FILTERS);});
// Every open starts from the applied filters; every close -- Apply, Cancel, Escape, a press outside -- leaves no draft behind.
c.panel.addEventListener('beforetoggle',event=>{if(event.newState==='open')setDraft(c,applied);});
c.panel.addEventListener('toggle',event=>{const open=event.newState==='open';if(!restricted())c.filter.setAttribute('aria-expanded',String(open));
if(open){follow(c);(radios(c,FILTERS[0]).find(radio=>radio.checked)||radios(c,FILTERS[0])[0])?.focus();}else setDraft(c,applied);});
c.panel.addEventListener('keydown',event=>{if(event.key==='Enter'&&event.target.matches?.('input[type="radio"]')){event.preventDefault();event.target.checked=true;}});
c.panel.querySelector('[data-filter-action="cancel"]')?.addEventListener('click',()=>c.panel.hidePopover());
c.panel.querySelector('[data-filter-action="apply"]')?.addEventListener('click',()=>{const next=draft(c);c.panel.hidePopover();applyFilters(c,next);});
window.addEventListener('resize',()=>place(c));
document.addEventListener('scroll',()=>place(c),{capture:true,passive:true});
c.newest?.addEventListener('click',()=>{histories.clear();restart();void fetchPage();});
document.getElementById('ev-view')?.addEventListener('click',event=>{const button=event.target.closest?.('[data-view]');if(button)setView(button.dataset.view);});
const toggle=document.getElementById('ev-live');toggle?.addEventListener('change',()=>{live=toggle.checked;choose(live);stopFollowing();syncLive();if(live)catchUp();});
document.getElementById('event-list')?.addEventListener('scroll',()=>{if(live&&c.newest&&!c.newest.hidden&&following())schedule();},{passive:true});
// The handheld header and labels follow the header's size, a font arriving and the 780px mode change.
const header=document.querySelector('#view-events > .dp-activity-card > .card-header');
if(header)new ResizeObserver(fitHeader).observe(header);
document.fonts?.addEventListener('loadingdone',fitHeader);
HANDHELD.addEventListener('change',()=>{fitHeader();syncFilter(c);});
syncFilter(c);syncView();syncLive();fitHeader();return c;}
function parseTimestamp(value){if(!value)return null;try{if(typeof parseApiDate==='function')return parseApiDate(value);}catch(_){}const raw=String(value),d=new Date(/[zZ]|[+-]\d\d:\d\d$/.test(raw)?raw:`${raw.replace(' ','T')}Z`);return Number.isNaN(d.getTime())?null:d;}
// In the page's language (English as en-US, as always), in the installation's display time zone.
function formatTimestamp(value){const d=parseTimestamp(value);if(!d)return String(value||'—');let zone='UTC';try{zone=dpDisplayTimezone();}catch(_){}const tag=window.DPI18n.intlLocale(),locale=tag==='en'?'en-US':tag;try{return new Intl.DateTimeFormat(locale,{timeZone:zone,year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit',second:'2-digit'}).format(d);}catch(_){return d.toLocaleString(locale);}}
function empty(list,text){const e=document.createElement('div');e.className='empty';e.textContent=text;list.appendChild(e);}
function subjectLine(event){const parts=[T(CATEGORIES.has(event.category)?`activity.category.${event.category}`:'activity.category.event')];const name=event.name?String(event.name):'';if(name)parts.push(name);if(event.transfer_id!==null&&event.transfer_id!==undefined)parts.push(`#${event.transfer_id}`);return parts.join(' · ');}
// A row's words from its event: drawn with the row, and again in place on a language change
// (an open Details and the list's scroll stay as they are).
function levelWords(sev){return T(sev==='warning'?'activity.level.warning':sev==='error'?'activity.level.error':'activity.level.info');}
function relabel(row){const event=row._dpEvent;if(!event)return;const sev=String(event.severity||'info').toLowerCase();row.querySelector('.dp-activity-level')?.setAttribute('aria-label',levelWords(sev));
const subject=row.querySelector('.dp-activity-transfer');if(subject)subject.textContent=subjectLine(event);const summary=row.querySelector('.dp-activity-detail > summary');if(summary)summary.textContent=T('activity.details');
const time=row.querySelector('.dp-activity-time');if(time)time.textContent=formatTimestamp(event.occurred_at);
const related=row.querySelector('.dp-activity-related');if(related)related.textContent=T('activity.group.related',{id:String(row._dpRelated)});const mark=row.querySelector('.dp-activity-match');if(mark)mark.textContent=T('activity.group.match');}
let lastShown=null;// {payload,c}: the page on screen
function render(payload,c){const list=document.getElementById('event-list');if(!list)return;lastShown={payload,c};list.replaceChildren();const items=Array.isArray(payload?.items)?payload.items:[];if(!items.length){if(search.completeness()!=='complete')empty(list,T('activity.empty.searched_so_far'));else if(filters(search.accepted()))empty(list,T('activity.empty.filtered'));else empty(list,payload?.history_started_at?T('activity.empty.history_begins',{date:formatTimestamp(payload.history_started_at)}):T('activity.empty.none'));}
if(payload?.view==='grouped')for(const item of items)list.appendChild(item?.kind==='transfer'?groupSection(item):eventRow(item?.event||{}));
else for(const event of items)list.appendChild(eventRow(event));
document.dispatchEvent(new CustomEvent('downloadpulse:activity-rendered'));}
// One event's row, in both views. In an open group (`group`, its transfer id) it also says which
// other transfer an event it shares concerns ("related #N") and whether the search or filters match it.
function eventRow(event,{group=null,match=false}={}){const row=document.createElement('div');row.className='dp-activity-row';row.dataset.eventType=String(event.type||'');const sev=String(event.severity||'info').toLowerCase();const level=document.createElement('div');level.className=`elevel dp-activity-level ${sev==='warning'?'warn':sev==='error'?'error':'info'}`;level.setAttribute('role','img');level.setAttribute('aria-label',levelWords(sev));const copy=document.createElement('div');copy.className='dp-activity-copy';const msg=document.createElement('div');msg.className='emsg dp-activity-message';msg.textContent=String(event.message??'');copy.appendChild(msg);const subject=document.createElement('div');subject.className='ename dp-activity-transfer';subject.textContent=subjectLine(event);copy.appendChild(subject);if(typeof event.original_resource==='string'&&event.original_resource){const origin=document.createElement('div');origin.className='ename dp-activity-provenance';origin.dataset.tooltip=event.original_resource;origin.textContent=event.original_resource;copy.appendChild(origin);}if(event.detail){const detail=document.createElement('details');detail.className='dp-activity-detail';if(opened.has(event.id))detail.open=true;detail.addEventListener('toggle',()=>{if(detail.open)opened.add(event.id);else opened.delete(event.id);});const summary=document.createElement('summary');summary.textContent=T('activity.details');const body=document.createElement('div');body.className='dp-activity-detail-text';body.textContent=String(event.detail);detail.append(summary,body);copy.appendChild(detail);}const time=document.createElement('div');time.className='etime dp-activity-time';time.textContent=formatTimestamp(event.occurred_at);row._dpEvent=event;row.append(level,copy,time);
if(group!==null){const other=event.transfer_id===group?event.related_transfer_id:event.transfer_id;
if(Number.isInteger(other)&&other!==group){row._dpRelated=other;const related=document.createElement('span');related.className='dp-activity-related';related.textContent=T('activity.group.related',{id:String(other)});subject.after(related);}
if(match){row.classList.add('dp-activity-row--match');const mark=document.createElement('span');mark.className='dp-activity-match';mark.textContent=T('activity.group.match');msg.before(mark);}}
return row;}
// ── By item ──
// A group: its header -- a button with DP's chevron (right closed, down open), the
// transfer's current title, #id, how many of its events match and its newest
// event's time -- the transfer it was merged into, and its events' region.
const groupId=section=>Number(section.dataset.transferId);
const liveSection=id=>document.querySelector(`#event-list > .dp-activity-group[data-transfer-id="${id}"]`);
function filtered(){return filters(shownQuery);}
function groupSection(item){const id=Number(item.transfer_id),region=`dp-activity-group-${id}`,open=expanded.has(id);
const section=document.createElement('section');section.className='dp-activity-group';section.dataset.transferId=String(id);section._dpGroup=item;if(!item.available)section.dataset.unavailable='';
const head=document.createElement('div');head.className='dp-activity-group-head';
const toggle=document.createElement('button');toggle.type='button';toggle.className='dp-activity-group-toggle';toggle.id=`${region}-toggle`;toggle.setAttribute('aria-controls',region);toggle.setAttribute('aria-expanded',String(open));
toggle.innerHTML=`<span class="dp-activity-group-chevron" aria-hidden="true">${window.DPIcons?.svg?.('chevronRight')||''}</span><span class="dp-activity-copy"><span class="dp-activity-group-name"></span><span class="ename dp-activity-group-meta"></span></span><span class="etime dp-activity-time"></span>`;
toggle.addEventListener('click',()=>setExpanded(groupId(section),!expanded.has(groupId(section))));head.appendChild(toggle);
if(Number.isInteger(item.consolidated_into)){const owner=document.createElement('button');owner.type='button';owner.className='btn btn-ghost btn-sm dp-activity-group-owner';owner.setAttribute('aria-haspopup','dialog');owner.addEventListener('click',()=>window.showDetail?.(item.consolidated_into));head.appendChild(owner);}
const events=document.createElement('div');events.className='dp-activity-group-events';events.id=region;events.setAttribute('role','group');events.setAttribute('aria-labelledby',toggle.id);events.hidden=!open;
section.append(head,events);labelGroup(section);if(open)showHistory(section);return section;}
// The header's words, drawn with it and again in place on a language change.
function labelGroup(section){const item=section._dpGroup;if(!item)return;const id=Number(item.transfer_id);
const name=typeof transferTitle==='function'?transferTitle({display_name:item.name,display_name_parts:item.name_parts}):String(item.name||'');
section.querySelector('.dp-activity-group-name').textContent=name||`#${id}`;
const count=T(filtered()?'activity.group.matching':'activity.group.events',{count:Number(item.events)||0,more:item.events_more?'yes':'no'});
section.querySelector('.dp-activity-group-meta').textContent=[name?`#${id}`:'',count,item.available?'':T('activity.group.unavailable')].filter(Boolean).join(' · ');
section.querySelector('.dp-activity-group-toggle > .dp-activity-time').textContent=formatTimestamp(item.newest_at);
const owner=section.querySelector('.dp-activity-group-owner');if(owner)owner.textContent=T('activity.group.merged_into',{id:String(item.consolidated_into)});
const region=section.querySelector('.dp-activity-group-events');if(region)paintControls(section,region);}
function setExpanded(id,open){const section=liveSection(id);if(open)expanded.add(id);else{expanded.delete(id);histories.delete(id);}
if(!section)return;section.querySelector('.dp-activity-group-toggle')?.setAttribute('aria-expanded',String(open));const region=section.querySelector('.dp-activity-group-events');
if(region){region.hidden=!open;if(!open){region.replaceChildren();region.removeAttribute('aria-busy');}}if(open)showHistory(section);}
// An open group shows what it holds, or asks for its history's newest page.
function showHistory(section){if(!histories.has(groupId(section)))void loadHistory(groupId(section));paintHistory(section);}
// One page of the group's history (transfer=<id>, in the snapshot it began in),
// and -- where a search or filter applies -- which of those events match: the
// same page asked again with the filters (transfer ANDs them), from its newest event.
async function loadHistory(id,{older=false}={}){let state=histories.get(id);
if(!older||!state){state={snapshot:cursor.snapshot,items:[],before:null,more:false,matched:new Set(),loading:false,failed:null};histories.set(id,state);}
if(state.loading)return;state.loading=true;state.failed=null;const shown=liveSection(id);if(shown)paintHistory(shown);
const base=new URLSearchParams();base.set('transfer',String(id));base.set('limit',String(pageSize()));if(state.snapshot!==null)base.set('snapshot',String(state.snapshot));
const page=new URLSearchParams(base);if(older&&state.before!==null)page.set('before',String(state.before));
try{const answer=await api('GET',`/events?${page.toString()}`);const items=Array.isArray(answer?.items)?answer.items:[];let matched=[];
if(filtered()&&items.length){const match=new URLSearchParams(base);match.set('snapshot',String(answer.snapshot));match.set('before',String(items[0].id+1));match.set('timeframe',applied.timeframe);if(cursor.windowStart!==null&&applied.timeframe!=='all')match.set('window_start',String(cursor.windowStart));if(applied.level)match.set('level',applied.level);if(applied.category)match.set('category',applied.category);if(shownQuery)match.set('search',shownQuery);
const found=await api('GET',`/events?${match.toString()}`);matched=(Array.isArray(found?.items)?found.items:[]).map(event=>event.id);}
if(histories.get(id)!==state)return;
if(state.snapshot===null&&Number.isInteger(answer?.snapshot))state.snapshot=answer.snapshot;
state.items.push(...items);state.more=Boolean(answer?.has_more);state.before=state.more?answer.next_before:null;matched.forEach(each=>state.matched.add(each));}
catch(error){if(histories.get(id)!==state)return;state.failed=(()=>{try{return sanitizeErrorMsg(error?.message||error);}catch(_){return String(error?.message||error);}})();}
finally{if(histories.get(id)===state){state.loading=false;const section=liveSection(id);if(section)paintHistory(section);}}}
// The region: "Newer events" (when this investigation's page found newer matching events than
// the group was read at), the events, then "Load older" while the server says more remain.
function paintHistory(section){const id=groupId(section),state=histories.get(id),region=section.querySelector('.dp-activity-group-events');if(!state||!region||region.hidden)return;
let rows=region.querySelector(':scope > .dp-activity-group-rows');if(!rows){rows=document.createElement('div');rows.className='dp-activity-group-rows';region.replaceChildren(rows);}
const marking=filtered();rows.replaceChildren(...state.items.map(event=>eventRow(event,{group:id,match:marking&&state.matched.has(event.id)})));
if(state.loading)region.setAttribute('aria-busy','true');else region.removeAttribute('aria-busy');paintControls(section,region);}
function control(region,name,key,act){let button=region.querySelector(`:scope > [data-group-action="${name}"]`);
if(!button){button=document.createElement('button');button.type='button';button.className='btn btn-ghost btn-sm dp-activity-group-action';button.dataset.groupAction=name;button.addEventListener('click',act);if(name==='newer')region.prepend(button);else region.appendChild(button);}
button.textContent=T(key);return button;}
function paintControls(section,region){const id=groupId(section),state=histories.get(id),item=section._dpGroup;if(!state||region.hidden)return;
const newer=control(region,'newer','activity.group.newer',()=>{histories.delete(id);void loadHistory(id);});
newer.hidden=!(state.snapshot!==null&&Number(item?.newest_id)>state.snapshot);
const older=control(region,'older','activity.group.load_older',()=>void loadHistory(id,{older:true}));
const wasFocused=document.activeElement===older;older.hidden=!state.more;older.disabled=state.loading;if(wasFocused&&older.hidden)section.querySelector('.dp-activity-group-toggle')?.focus();
let note=region.querySelector(':scope > .dp-activity-group-note');if(!note){note=document.createElement('div');note.className='empty dp-activity-group-note';region.appendChild(note);}
note.textContent=state.failed!==null?T('activity.load_failed',{message:state.failed}):state.loading&&!state.items.length?T('common.loading'):'';note.hidden=!note.textContent;}
// The page an answer to a `kind` request lands on, from the page it left.
function pageOf(kind,from,payload){let page=kind==='next'?from+1:kind==='previous'?from-1:kind==='last'?Number(payload?.page)||1:1;if(kind==='previous'&&payload?.has_newer===false)page=1;return Math.max(1,page);}
function accept(payload){const items=Array.isArray(payload?.items)?payload.items:[];const previous=nav||{page:1,pages:null,lastUnavailable:null};const kind=request.kind;
// A restored page is the page it was (restoreInvestigation); every other is reached from the one before.
const page=kind==='restore'?request.page:pageOf(kind,previous.page,payload);
// A page count is only ever the server's (from Last); an answer whose final page is unproven cannot offer Last.
const pages=kind==='last'?page:previous.pages;
const lastUnavailable=payload?.search?.finality==='unproven'?{condition:'unproven'}:previous.lastUnavailable||null;
nav={page,pages,lastUnavailable,first:items.length?items[0].id:null,oldest:payload?.has_more?payload.next_before:null,following:payload?.has_more?(payload.more_after_next?2:1):0};
answered={cursor:{...cursor},request:{kind:kind||null,before:request.before??null,after:request.after??null},page};
if(payload?.view==='grouped'){trail=trail.slice(0,page-1);trail[page-1]=request.before??null;}}
// An answer that could not search every event says why here, with its pages.
const INCOMPLETE=Object.freeze({index_incomplete:'activity.search.index_incomplete',unavailable:'search.unavailable'});
function renderPagination(payload,c){if(!c.pagination||!nav)return;c.newest.hidden=!payload?.newer_available;const incomplete=INCOMPLETE[search.completeness()]?T(INCOMPLETE[search.completeness()]):'';c.info.textContent=[nav.pages?T('activity.page_of',{page:nav.page,pages:nav.pages}):'',incomplete].filter(Boolean).join(' · ');
window.DPPager.render(c.pager,{page:nav.page,following:nav.following,actions:ACTIONS,lastUnavailable:unavailableWords(nav.lastUnavailable),pending});
c.pagination.hidden=!(nav.page>1||nav.following>0||payload?.newer_available||incomplete);}
function renderFailure(c,message){const list=document.getElementById('event-list');lastShown={failure:message,c};if(list){list.replaceChildren();empty(list,T('activity.load_failed',{message}));}if(c.pagination)c.pagination.hidden=true;}
function setPending(c,value){pending=value;window.DPPager.pending(c.pager,value);}
// ── Auto Refresh ──
const active=()=>Boolean(document.getElementById('view-events')?.classList.contains('active'));
const connected=()=>document.documentElement.dataset.dpPulse==='connected';
// The newest page, read from its top: the only view a new investigation may replace.
function following(){const list=document.getElementById('event-list');return Boolean(nav&&nav.page===1&&(!list||list.scrollTop<=TOP_SLACK));}
function stopFollowing(){if(timer){clearTimeout(timer);timer=null;}dirty=false;}
function syncLive(){const input=document.getElementById('ev-live');if(!input)return;input.checked=live;const island=input.closest('.dp-activity-live'),status=document.getElementById('ev-live-status');const state=!live?'off':connected()?'live':'unavailable';
const text=T(state==='off'?'activity.live.off':state==='live'?'activity.live.on':'activity.live.unavailable');
if(island){island.dataset.state=state;if(state==='unavailable')island.dataset.tooltip=text;else island.removeAttribute('data-tooltip');}if(status)status.textContent=text;}
function schedule(){if(!timer)timer=setTimeout(()=>{timer=null;catchUp();},COALESCE_MS);}
// Bring the view up to the journal: a new investigation at the newest event
// when following, else only say whether newer events exist.
function catchUp(){if(!live||!active())return;const c=bind();if(!c)return;if(pending){dirty=true;return;}
if(!nav||following()){const kept={cursor,request,nav,answered};restart();void fetchPage({quiet:kept});return;}
if(hinted!==null&&cursor.snapshot!==null){if(hinted!==cursor.snapshot)renderPagination({newer_available:true},c);return;}
void probeNewer(c);}
// Whether events newer than this investigation's snapshot exist: the page's
// own newer_available, from one bounded one-row request in the same snapshot.
async function probeNewer(c){const snapshot=cursor.snapshot,mine=investigation;if(snapshot===null)return;
try{const payload=await api('GET',`/events?limit=1&snapshot=${encodeURIComponent(String(snapshot))}`);if(mine===investigation&&live&&payload?.newer_available)renderPagination({newer_available:true},c);}catch(_){}}
function hint(event){const latest=Number(event?.detail?.latest);if(Number.isInteger(latest)&&latest>=0)hinted=latest;if(!live||!active())return;if(hinted!==null&&hinted===cursor.snapshot)return;schedule();}
document.addEventListener('downloadpulse:activity-journal-changed',hint);
document.addEventListener('downloadpulse:pulse-connected',()=>{hinted=null;syncLive();if(live)catchUp();});
document.addEventListener('downloadpulse:pulse-lost',()=>{hinted=null;syncLive();});
// Every entry to the page restores the session's choice; a departure stops following.
document.addEventListener('downloadpulse:navigation',event=>{live=event.detail?.view==='events'&&wanted();stopFollowing();syncLive();const panel=document.getElementById('ev-filter-panel');if(event.detail?.view!=='events'&&panel?.matches(':popover-open'))panel.hidePopover();});
// Already the page shown when this owner arrives (chosen while later scripts were still loading,
// app.js enterPage): that entry restores the session's choice too.
if(active()){live=wanted();syncLive();}
async function fetchPage({quiet=false}={}){const c=bind();if(!c||typeof api!=='function')return null;const ticket=search.request();const params=new URLSearchParams();params.set('limit',String(pageSize()));params.set('timeframe',applied.timeframe);if(applied.level)params.set('level',applied.level);if(applied.category)params.set('category',applied.category);if(ticket.query)params.set('search',ticket.query);if(cursor.snapshot!==null)params.set('snapshot',String(cursor.snapshot));if(cursor.windowStart!==null)params.set('window_start',String(cursor.windowStart));if(request.before!=null)params.set('before',String(request.before));if(request.after!=null)params.set('after',String(request.after));if(request.kind==='last')params.set('last','true');if(view==='grouped')params.set('view','grouped');const list=document.getElementById('event-list');list?.setAttribute('aria-busy','true');setPending(c,true);
try{const payload=await api('GET',`/events?${params.toString()}`,null,0,{signal:ticket.signal});if(!search.settle(ticket,payload?.search))return null;if(cursor.snapshot===null&&Number.isInteger(payload?.snapshot)){cursor.snapshot=payload.snapshot;cursor.windowStart=Number.isFinite(payload?.window_start)?payload.window_start:null;}const commit=()=>{accept(payload);shownQuery=ticket.query||'';pending=false;render(payload,c);renderPagination(payload,c);};
// The page turn this request makes is already sliding here: its placeholder crossfades into the page, or -- not yet drawn -- the slide draws it. Every other answer is shown in place.
const t=turn;if(t&&t.request===request){turn=null;t.ended=true;if(t.shown)replace(commit);else{t.paint=()=>{if(search.current(ticket))replace(commit);};await t.motion.done;}}
else{endTurn(t);replace(commit);}
if(dirty){dirty=false;schedule();}return payload;}
catch(error){if(!search.current(ticket))return null;const message=(()=>{try{return sanitizeErrorMsg(error?.message||error);}catch(_){return String(error?.message||error);}})();
// The turn did not happen: the page it left comes back.
const t=turn;endTurn(t);const back=()=>{if(t?.shown)replace(()=>list?.replaceChildren(...t.source));};
// A Last the server cannot prove leaves the page as it was and says why.
if(request.kind==='last'&&error?.status===409&&nav){back();nav={...nav,lastUnavailable:{served:String(error.detail?.message||message)}};setPending(c,false);renderPagination({newer_available:!c.newest.hidden},c);try{toast(unavailableWords(nav.lastUnavailable),'warn');}catch(_){}return null;}
setPending(c,false);
// An Auto Refresh that fails keeps the page -- and its snapshot, cursors and
// pager -- as they were and says nothing; the next hint or reconnect tries again.
if(quiet){cursor=quiet.cursor;request=quiet.request;nav=quiet.nav;answered=quiet.answered;dirty=false;return null;}
if(search.fail(ticket,error)==='retried'){back();return null;}replace(()=>renderFailure(c,message));try{toast(message,'error');}catch(_){}return null;}
finally{if(search.current(ticket))list?.removeAttribute('aria-busy');}}
function load(){const restore=DPWindowState.take('activity');if(restore&&typeof restore==='object')return restoreInvestigation(restore);histories.clear();restart();return fetchPage();}
// ── The desktop window's state (DPWindowState) ─────────────────────────
// A released window comes back to the same investigation: its filters and
// search, and -- where the Activity Log was the page shown -- the same
// snapshot, page, open details and scroll (newer events then show as "Show
// newest events", as on a window that was only hidden). Elsewhere it is an
// ordinary entry with the filters and search kept. Auto Refresh is the tab
// session's own choice (sessionStorage), which a relaunched window has lost:
// it is said back as soon as the state arrives, before any page is entered.
const isId=value=>Number.isInteger(value)&&value>=0;
DPWindowState.register('activity-live',{capture:()=>chosen()});
DPWindowState.ready.then(()=>{const on=DPWindowState.take('activity-live');if(typeof on==='boolean')choose(on);});
// While a page is being asked for, what it will show is not yet known: the window is kept.
DPWindowState.register('activity',{releasable:()=>!pending,capture(){const list=document.getElementById('event-list');
return{shown:!!document.getElementById('view-events')?.classList.contains('active'),applied:{...applied},search:document.getElementById('ev-search')?.value||'',
cursor:answered?{...answered.cursor}:{snapshot:null,windowStart:null},request:answered?{...answered.request}:{kind:null,before:null,after:null},
nav:answered&&nav?{page:answered.page,pages:nav.pages,lastUnavailable:nav.lastUnavailable}:null,
open:[...(list?.querySelectorAll('.dp-activity-row')||[])].map(row=>row._dpEvent?.id).filter(id=>isId(id)&&opened.has(id)),
view,expanded:[...expanded].slice(-100),trail:answered&&view==='grouped'?trail.slice(0,answered.page):[],
scroll:list?.scrollTop||0};}});
function restoreInvestigation(r){const c=bind();
applied=Object.freeze(Object.fromEntries(FILTERS.map(key=>[key,typeof r.applied?.[key]==='string'?r.applied[key]:DEFAULT_FILTERS[key]])));
if(c){setDraft(c,applied);syncFilter(c);}
if(typeof r.search==='string'&&search)search.restore(r.search.slice(0,512));
if(r.view==='events'||r.view==='grouped'){view=r.view;chooseView(view);syncView();}
expanded=new Set(Array.isArray(r.expanded)?r.expanded.filter(id=>isId(id)&&id>0):[]);histories.clear();
restart();
if(!r.shown||!isId(r.cursor?.snapshot))return fetchPage();
opened=new Set(Array.isArray(r.open)?r.open.filter(isId):[]);
cursor={snapshot:r.cursor.snapshot,windowStart:Number.isFinite(r.cursor.windowStart)?r.cursor.windowStart:null};
const page=Number.isInteger(r.nav?.page)&&r.nav.page>0?r.nav.page:1;
nav={page,pages:Number.isInteger(r.nav?.pages)?r.nav.pages:null,lastUnavailable:r.nav?.lastUnavailable||null,first:null,oldest:null,following:0};
trail=Array.isArray(r.trail)?r.trail.map(value=>isId(value)?value:null):[];
request=r.request?.kind==='last'?{kind:'last'}:{kind:'restore',page,before:isId(r.request?.before)?r.request.before:null,after:isId(r.request?.after)?r.request.after:null};
// Behind the starting cover (DPWindowState.hold); its scroll only while
// this is still the investigation shown -- a filter, search, refresh or page the person
// chose since supersedes them.
const mine=investigation,restored=request;
return DPWindowState.hold(fetchPage().then(result=>{if(mine!==investigation||request!==restored)return result;const list=document.getElementById('event-list');
if(list&&Number.isFinite(r.scroll))list.scrollTop=r.scroll;return result;}));}
// A language change: the rows on screen are relabelled in place (an empty or failed page is said again),
// and the controls this owner words follow (the static markup is ui-i18n.js's).
document.addEventListener('downloadpulse:locale-changed',()=>{const c=controls();if(!c||!bound)return;const list=document.getElementById('event-list');
const rows=list?Array.from(list.querySelectorAll('.dp-activity-row')):[],groups=list?Array.from(list.querySelectorAll(':scope > .dp-activity-group')):[];if(rows.length||groups.length){rows.forEach(relabel);groups.forEach(labelGroup);}
else if(lastShown?.failure!==undefined)renderFailure(lastShown.c,lastShown.failure);else if(lastShown)render(lastShown.payload,lastShown.c);
if(nav)renderPagination({newer_available:!c.newest.hidden},c);syncFilter(c);syncLive();fitHeader();});
window.DPActivityLog=Object.freeze({load,formatTimestamp});
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',bind,{once:true});else bind();
})();
