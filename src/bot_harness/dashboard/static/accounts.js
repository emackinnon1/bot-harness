const $ = selector => document.querySelector(selector);
const accountId = Number(document.body.dataset.accountId) || null;
let csrf = '', current = null, accounts = [], tab = 'overview', editing = null;
const platforms = ['bluesky', 'mastodon', 'reddit', 'instagram', 'tiktok'];
function node(tag, text, className) {
  const element = document.createElement(tag); if (text != null) element.textContent = text;
  if (className) element.className = className; return element;
}
function date(value) { return value ? new Date(value * 1000).toLocaleString() : 'Not scheduled'; }
async function api(path, data) {
  const response = await fetch(path, data ? {method:'POST', headers:{'X-CSRF-Token':csrf}, body:new URLSearchParams(data)} : {});
  const result = await response.json();
  if (!response.ok) { if(response.status===401) signedOut(); throw new Error(typeof result.detail==='string' ? result.detail : 'Invalid request'); }
  return result;
}
function signedOut() { csrf=''; $('#workspace').hidden=true; $('#login-panel').hidden=false; $('#logout').hidden=true; $('#connection').textContent='Not connected'; }
function table(headers, rows) {
  const wrap=node('div',null,'table-scroll'), grid=node('table'), head=node('tr');
  headers.forEach(label=>head.append(node('th',label))); grid.append(head);
  rows.forEach(values=>{ const row=node('tr'); values.forEach(value=>{const cell=node('td'); cell.append(value instanceof Node ? value : node('span',value)); row.append(cell);}); grid.append(row); });
  if(!rows.length) grid.append(node('caption','No records yet'));
  wrap.append(grid); return wrap;
}
function action(label, callback) { const button=node('button',label); button.type='button'; button.addEventListener('click',()=>Promise.resolve(callback()).catch(showError)); return button; }
function showError(error) { $('#notice').textContent=error.message; $('#notice').className='issue'; }
function errorDetails(error) { const details=node('details'); details.dataset.key=error||''; details.append(node('summary','Details'),node('pre',error||'')); return details; }
function renderList() {
  $('#account-list').replaceChildren(); const search=$('#search').value.toLowerCase();
  accounts.filter(a=>`${a.platform} ${a.account} ${a.username}`.toLowerCase().includes(search)).forEach(a=>{
    const link=node('a',a.username||a.account); link.href=`/accounts/${a.id}`;
    const row=node('tr'); [link,a.platform,a.status,a.pending_queue,date(a.next_run)].forEach(value=>{const cell=node('td');cell.append(value instanceof Node?value:node('span',value));row.append(cell);}); $('#account-list').append(row);
  });
}
function renderDetail() {
  if(!current) return;
  const content=$('#account-content'); const expanded=Array.from(content.querySelectorAll('details[open]')).map(detail=>detail.dataset.key); content.replaceChildren();
  $('#title').textContent=`${current.account.username||current.account.slug} / ${current.account.platform}`;
  $('#tabs').querySelectorAll('button').forEach(button=>button.setAttribute('aria-current',button.dataset.tab===tab?'page':'false'));
  if(tab==='overview') {
    const summary=node('div',null,'summary'); summary.append(node('strong',current.account.status),node('span',`${current.queue.filter(q=>q.status==='pending').length} queued`),node('span',`${current.behaviors.length} behaviors`));content.append(summary);
    current.snapshots.forEach(snapshot=>{
      let metrics={}; try { metrics=JSON.parse(snapshot.metrics); } catch {}
      content.append(node('p',`Last snapshot: ${date(snapshot.fetched_at)}`,'muted'));
      content.append(table(['Metric','Value'],Object.entries(metrics)));
      if(snapshot.error) {content.append(node('p','Status refresh failed. Previous metrics may be stale.','issue'),errorDetails(snapshot.error));}
    });
    content.append(node('h2','Jobs'),table(['Task','Status','Scheduled','Issue','Actions'],current.jobs.map(job=>[
      job.kind,job.status,date(job.due_at),job.error?errorDetails(job.error):'',
      job.status==='awaiting_input' ? node('span','Manual browser access unavailable','muted') :
      ['pending','running'].includes(job.status) ? action('Cancel',async()=>{await api(`/api/jobs/${job.id}/cancel`,{});await refresh();}) : ''
    ])));
  } else if(tab==='queue') {
    const reddit=current.account.platform==='reddit';
    content.append(table(['Kind',...(reddit?['Title']:[]),'Content','Scheduled','Status','Actions'],current.queue.map(item=>[
      item.kind,...(reddit?[item.title||(item.kind==='post'?'Agent chooses':'')]:[]),
      item.exact_text||item.brief,date(item.scheduled_at),item.status,
      item.status==='pending'?queueActions(item):item.last_error?errorDetails(item.last_error):''
    ])));
  }
  else if(tab==='behaviors') content.append(table(['Name','Prompt','Interval','Enabled','Actions'],current.behaviors.map(item=>[
    item.name,item.prompt,`${item.interval_minutes} minutes`,item.enabled?'Yes':'No',behaviorActions(item)
  ])));
  else if(tab==='activity') content.append(table(['Time','Action','Decision','Reason'],current.activity.map(event=>[event.ts,event.action,event.allowed?'Allowed':'Blocked',event.reason])));
  else content.append(node('p',`Account ${current.account.slug} (${current.account.id})`),action('Edit account',()=>openEditor('account',current.account)),action(current.account.status==='active'?'Disable account':'Enable account',async()=>{const enable=current.account.status!=='active';if(confirm(enable?'Enable work for this account? Verify its credentials and login first.':'Disable this account?')){await api(`/api/accounts/${accountId}/${enable?'enable':'disable'}`,{});await refresh();}}));
  content.querySelectorAll('details').forEach(detail=>{detail.open=expanded.includes(detail.dataset.key);});
}
async function refresh() {
  if(document.hidden) return;
  try {
    if(!csrf) csrf=(await api('/api/session')).csrf;
    if(!csrf){signedOut();$('#notice').textContent='';return;}
    if(!accountId)accounts=await api('/api/accounts');
    $('#workspace').hidden=false;$('#login-panel').hidden=true;$('#logout').hidden=false;$('#connection').textContent='Connected';
    if(accountId) {current=await api(`/api/accounts/${accountId}`);$('#add-account-btn').hidden=true;$('#overview').hidden=true;$('#detail').hidden=false;if(!$('#editor').open)renderDetail();}
    else renderList();
  }catch(error){showError(error);}
}
function queueActions(item) {
  const actions=node('div',null,'toolbar');actions.append(action('Edit',()=>openEditor('queue',item)),action('Cancel',async()=>{if(confirm('Cancel this queue item?')){await api('/api/queue/cancel',{item_id:item.id,platform:current.account.platform,account:current.account.slug});await refresh();}}));return actions;
}
function behaviorActions(item) {
  const actions=node('div',null,'toolbar');actions.append(action('Edit',()=>openEditor('behavior',item)),action(item.enabled?'Disable':'Enable',async()=>{await api('/api/behavior',{name:item.name,enabled:String(!item.enabled)});await refresh();}),action('Delete',async()=>{if(confirm('Delete this behavior?')){await api('/api/behavior/delete',{name:item.name});await refresh();}}));return actions;
}
function field(name,label,value='',type='text',options) {
  const wrapper=node('label',label); let input;
  if(options){ input=node('select');options.forEach(option=>{const el=node('option',option);el.value=option;input.append(el);});}
  else input=node(type==='textarea'?'textarea':'input');
  input.name=name; if(input.tagName==='INPUT') input.type=type;
  if(type==='checkbox') input.checked=!!value; else input.value=value??'';
  wrapper.append(input);return wrapper;
}
function localDate(epoch) { const dt=new Date(epoch*1000);dt.setMinutes(dt.getMinutes()-dt.getTimezoneOffset());return dt.toISOString().slice(0,16); }
function openEditor(kind,item={}) {
  editing={kind,item}; const fields=$('#fields');fields.replaceChildren();$('#editor-error').textContent='';$('#editor-title').textContent=`${item.id||item.name?'Edit':'Add'} ${kind}`;
  if(kind==='account') {
    if(!accountId) fields.append(field('platform','Platform','reddit','text',platforms),field('account','Account slug'));
    fields.append(field('username','Username',item.username),field('email','Email',item.email),field('password','Password (blank keeps existing)','', 'password'),field('api_token','API token (blank keeps existing)','', 'password'),field('totp_secret','TOTP secret (blank keeps existing)','', 'password'));
  }else if(kind==='behavior') fields.append(field('name','Name',item.name),field('prompt','Prompt / persona',item.prompt,'textarea'),field('start_urls','Start URLs',item.start_urls),field('interval_minutes','Interval (minutes)',item.interval_minutes||240,'number'),field('enabled','Enabled',item.enabled,'checkbox'),field('dry_run','Dry run',item.dry_run??true,'checkbox'));
  else fields.append(field('kind','Kind',item.kind||'post','text',['post','comment','reply']),field('target','Target',item.target),field('content','Text or AI brief',item.exact_text||item.brief,'textarea'),field('use_brief','Generate from brief',!!item.brief,'checkbox'),field('in_minutes','In minutes',0,'number'),field('scheduled_at','Or exact local time',item.scheduled_at?localDate(item.scheduled_at):'','datetime-local'),field('recur_every_seconds','Repeat interval (seconds; 0 = once)',item.recur_every_seconds||0,'number'),field('recur_until','Repeat until',item.recur_until?localDate(item.recur_until):'','datetime-local'));
  if(kind==='queue'&&current.account.platform==='reddit') {
    const title=field('title','Post title (blank lets the agent choose)',item.title);
    const input=title.querySelector('input'), kindInput=fields.querySelector('[name=kind]');
    input.maxLength=300;
    const updateTitle=()=>{title.hidden=kindInput.value!=='post';input.disabled=title.hidden;};
    kindInput.addEventListener('change',updateTitle);updateTitle();
    fields.insertBefore(title,fields.querySelector('[name=content]').parentElement);
  }
  if(kind==='behavior'&&item.name) fields.querySelector('[name=name]').readOnly=true;
  $('#editor').showModal();
}
$('#editor-form').addEventListener('submit',async event=>{
  event.preventDefault();const form=event.target,data=Object.fromEntries(new FormData(form));
  form.querySelectorAll('[type=checkbox]').forEach(input=>data[input.name]=String(input.checked));
  const {kind,item}=editing;
  if(accountId){data.platform=current.account.platform;data.account=current.account.slug;}
  if(kind==='queue') {
    data.text=data.use_brief==='true'?'':data.content;data.brief=data.use_brief==='true'?data.content:'';
    data.use_brief=String(data.use_brief==='true');
    data.scheduled_at=data.scheduled_at?new Date(data.scheduled_at).getTime()/1000:0;
    data.recur_until=data.recur_until?new Date(data.recur_until).getTime()/1000:0;
    if(item.id)data.item_id=item.id;
  }
  try {await api(kind==='account'?'/api/account/save':kind==='behavior'?'/api/behavior/save':item.id?'/api/queue/update':'/api/queue',data);$('#editor').close();await refresh();}
  catch(error){$('#editor-error').textContent=error.message;}
});
$('#login-form').addEventListener('submit',async event=>{event.preventDefault();try{const result=await api('/api/login',{token:new FormData(event.target).get('token')});csrf=result.csrf;event.target.reset();$('#notice').textContent='';await refresh();}catch(error){showError(error);}});
$('#logout').addEventListener('click',async()=>{await api('/api/logout',{});csrf='';signedOut();});
$('#search').addEventListener('input',renderList);
$('#tabs').addEventListener('click',event=>{if(event.target.dataset.tab){tab=event.target.dataset.tab;renderDetail();}});
$('#add-account-btn').addEventListener('click',()=>openEditor('account'));
$('#add-queue-btn').addEventListener('click',()=>openEditor('queue'));
$('#add-behavior-btn').addEventListener('click',()=>openEditor('behavior'));
$('#close-editor').addEventListener('click',()=>$('#editor').close());
$('#create-account-btn').addEventListener('click',()=>$('#register-modal').showModal());
$('#close-register').addEventListener('click',()=>$('#register-modal').close());
$('#register-form').addEventListener('submit',async event=>{event.preventDefault();try{const job=await api('/api/register',Object.fromEntries(new FormData(event.target)));location.href=`/accounts/${job.account_id}`;}catch(error){$('#register-error').textContent=error.message;}});
$('#refresh-status').addEventListener('click',async()=>{try{await api(`/api/accounts/${accountId}/refresh`,{});await refresh();}catch(error){showError(error);}});
document.querySelectorAll('[data-control]').forEach(button=>button.addEventListener('click',async()=>{try{await api(`/api/${button.dataset.control}`,{});await refresh();}catch(error){showError(error);}}));
setInterval(()=>{if(!$('#workspace').hidden)refresh();},5000);refresh();