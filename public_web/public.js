import {allowedFile,downloadPath,expiresIn,inspectUpload,localResume,parsePolicy,validId} from '/model.mjs';

const $=id=>document.getElementById(id);
const terminal=new Set(['ready','failed','canceled','interrupted']);
const stages={queued:'Queued',extracting:'Extracting audio',transcribing:'Transcribing',canceling:'Canceling',ready:'Ready',canceled:'Canceled',failed:'Failed',interrupted:'Interrupted'};
const errors={no_audio:'This file does not contain an audio track.',unsupported_format:'Choose a supported audio or video file.',invalid_media:'This file could not be read.',duration_limit:'This file is longer than the limit.',low_space:'Storage is temporarily full.',upload_busy:'Another upload is in progress.',capacity_full:'The queue is full. Try again later.',intake_paused:'New uploads are paused.',caption_revision_conflict:'The saved draft changed in another tab. Reload it when ready to discard unsaved changes.'};
const storageRoot='ezra-public-resume-v1:';
let workspace=null, bootstrap=null, epoch=0, policy=null, rows=[], view=null;
let file=null, resume=null, recovering=false, busy=false, poll=null, clock=null, visible=true, focusId=null, mediaUrl=null, expiryTimer=null;
let displayTicket=0;

function element(tag,text,cls) {
  const node=document.createElement(tag); if(text!==undefined)node.textContent=text;if(cls)node.className=cls;return node;
}
function msg(id,text='',error=false) {
  const node=$(id); if(node.textContent!==text)node.textContent=text;node.hidden=!text;node.dataset.error=String(error);
}
function button(label,fn,cls) {
  const node=element('button',label,cls);node.type='button';node.onclick=fn;return node;
}
const bytes=n=>n>=1024**3?(n/1024**3).toFixed(2)+' GiB':n>=1024**2?(n/1024**2).toFixed(1)+' MiB':n.toLocaleString()+' bytes';
function stamp(ms) {
  const n=Math.floor(Math.max(0,Number(ms)||0)/1000);
  return [Math.floor(n/3600),Math.floor(n/60)%60,n%60].map(x=>String(x).padStart(2,'0')).join(':');
}
const until=at=>Number.isFinite(at)?'Available until '+new Date(at*1000).toLocaleString(undefined,{dateStyle:'medium',timeStyle:'short'}):'';
const expired=job=>!!(job&&clock&&expiresIn(job.expires_at,clock.now,performance.now()-clock.at)===0);
function resetMedia() {
  const el=$('local-media');if(mediaUrl)URL.revokeObjectURL(mediaUrl);mediaUrl=null;
  if(el.hasAttribute('src')){el.pause();el.removeAttribute('src');el.load();}
  el.hidden=true;$('media-picker').value='';
}
function clearResult() {
  view=null;resetMedia();$('transcript-panel').hidden=true;$('caption-panel').hidden=true;
  $('segments').replaceChildren();$('cues').replaceChildren();$('copy-fallback').hidden=true;$('copy-text').value='';
  $('search').value='';$('result-title').textContent='Result';$('result-expiry').textContent='';msg('result-status');
}
function resetWorkspace() {
  epoch++;workspace=null;policy=null;rows=[];clock=null;file=null;resume=null;recovering=false;focusId=null;poll=null;
  clearResult();$('result-view').hidden=true;$('home').hidden=!visible;
  $('history-list').replaceChildren(element('p','Checking this browser’s workspace.','muted'));
  msg('upload-status'); controls();
}
function storeResume(value) {
  resume=localResume(value);
  try {
    if(resume)localStorage.setItem(storageRoot+workspace,JSON.stringify(resume));
    else localStorage.removeItem(storageRoot+workspace);
  }catch{}
  controls();
}
function restoreResume() {
  try {
    for(let i=localStorage.length-1;i>=0;i--){
      const key=localStorage.key(i);
      if(key?.startsWith(storageRoot)&&key!==storageRoot+workspace)localStorage.removeItem(key);
    }
    resume=localResume(JSON.parse(localStorage.getItem(storageRoot+workspace)));
  }catch{ /* keep in-memory record if storage is blocked */ }
  controls();
}
class HttpError extends Error {
  constructor(status,code,data){super(code||'request_failed');this.status=status;this.code=code;this.data=data;}
}
async function api(path,{method='GET',body,headers={},scope=true}={}) {
  const saved=workspace, token=epoch;
  if(scope&&!saved)throw new HttpError(401,'workspace_required');
  const reply=await fetch(path,{method,body,headers:{
    ...(method!=='GET'?{'X-Ezra-Write':'1'}:{}),...(scope?{'X-Ezra-Workspace':saved}:{}),...headers},
    credentials:'same-origin',cache:'no-store',redirect:'error',signal:AbortSignal.timeout(120000)});
  const data=reply.status===204?null:await reply.json().catch(()=>null);
  if(scope&&(token!==epoch||saved!==workspace))throw new HttpError(409,'workspace_changed');
  const echoed=reply.headers.get('X-Ezra-Workspace');
  if(scope&&(reply.status===401||echoed&&echoed!==saved||reply.ok&&echoed!==saved||data?.error==='workspace_changed')) {
    resetWorkspace();msg('global-status','This browser’s workspace changed. Choose your file again if needed.',true);
    void connect().then(refresh).catch(connectionError);
    throw new HttpError(409,'workspace_changed');
  }
  if(!reply.ok)throw new HttpError(reply.status,data?.error,data);
  return data;
}
async function handshake() {
  let data;
  try{data=await api('/api/workspace',{scope:false});}
  catch(error){
    if(error.status!==401)throw error;
    const started=await api('/api/workspace',{scope:false,method:'POST'});
    try{data=await api('/api/workspace',{scope:false});}
    catch(e){if(e.status===401)throw new HttpError(401,'cookie_blocked');throw e;}
    if(data?.generation!==started?.generation)throw new HttpError(409,'workspace_changed');
  }
  if(typeof data?.generation!=='string'||!/^[A-Za-z0-9_-]{8,160}$/.test(data.generation))throw new Error('Invalid workspace.');
  if(workspace&&workspace!==data.generation){
    resetWorkspace();msg('global-status','This browser’s workspace changed. Previous items will not appear here.',true);
  }
  workspace=data.generation; restoreResume();
}
function connect() {
  if(!bootstrap)bootstrap=(navigator.locks?.request?navigator.locks.request('ezra-public-workspace-bootstrap',handshake):handshake()).finally(()=>{bootstrap=null;});
  return bootstrap;
}
function connectionError(error) {
  if(error?.code==='workspace_changed')resetWorkspace();
  msg('global-status',error?.code==='cookie_blocked'?'Allow this site’s cookie to begin an upload.':'Could not confirm this browser’s workspace. Refresh to try again.',true);
}
function controls() {
  $('selected').hidden=!file;$('filename').textContent=file?.name||'';$('filesize').textContent=file?bytes(file.size):'';
  $('upload').textContent=recovering?'Resume upload':'Upload and transcribe';
  $('upload').disabled=busy||!workspace||!!allowedFile(file,policy)||(!policy?.intake&&!(recovering&&resume?.id));
  $('choose').disabled=busy||!workspace||!policy?.intake;
  $('remove-file').disabled=busy;$('language').disabled=busy||recovering;$('caption-mode').disabled=busy||recovering;
  $('resume-card').hidden=!workspace||!resume;$('discard').disabled=busy;$('resume-picker').disabled=busy;
}
function selectFiles(files,resuming=false) {
  if(busy||!workspace)return;
  if(files.length!==1){if(files.length>1)msg('upload-status','Choose one file. None of the dropped files were selected.',true);return;}
  if(!resuming&&!policy?.intake)return;
  const problem=allowedFile(files[0],policy);
  if(problem){msg('upload-status',problem,true);return;}
  file=files[0];recovering=resuming;msg('upload-status');controls();$('remove-file').focus({preventScroll:true});
}
function setPolicy(data) {
  policy=parsePolicy(data);
  if(!policy){$('limits').textContent='Uploads are unavailable. Refresh and try again.';controls();return;}
  const duration=policy.duration%3600===0?(policy.duration/3600)+' hours':
    policy.duration%60===0?(policy.duration/60)+' minutes':policy.duration+' seconds';
  $('limits').textContent=policy.formats.map(x=>x.toUpperCase()).join(', ')+' · Up to '+bytes(policy.limit)+' and '+duration+'.';
  $('choose').accept=policy.formats.map(x=>'.'+x).join(',');$('resume-picker').accept=$('choose').accept;$('caption-option').hidden=!policy.caption;
  const old=$('language').value, codes=policy.languages.filter(x=>/^[a-z]{2,3}$/.test(x));
  if($('language').options.length!==1+codes.length){
    const names=typeof Intl.DisplayNames==='function'?new Intl.DisplayNames(['en'],{type:'language'}):null;
    $('language').replaceChildren(new Option('Detect automatically','auto'),...codes.map(x=>new Option(names?.of(x)||x,x)));
    if(codes.includes(old))$('language').value=old;
  }
  const durationCopy=n=>Number.isFinite(n)&&n>0?(n%3600===0?(n/3600)+' hours':n+' seconds'):null;
  const result=durationCopy(data.retention_seconds??data.result_ttl_seconds), partial=durationCopy(data.upload_session_ttl_seconds);
  $('policy-detail').textContent='Originals and working files are removed after processing ends. '+
    (result?'Results expire after '+result+'. ':'Completed jobs show the exact result deadline. ')+
    (partial?'Unfinished transfers expire after '+partial+' without upload progress.':'Unfinished transfers also expire automatically.');
  controls();
}

function renderRows() {
  const history=$('history-list'), current=document.activeElement;
  const activeId=current?.closest('.job')?.dataset.id, action=current?.dataset.action;
  const list=document.createDocumentFragment();
  if(!rows.length)list.append(element('p','No jobs in this browser yet.','muted'));
  for(const job of rows){
    const item=element('article',undefined,'job');item.dataset.id=job.id;
    item.append(element('p',job.filename||'Untitled job','job-title'));
    const status=element('span',job.stage==='waiting_gpu'?'Waiting for processing':stages[job.state]||'Checking status','status-pill');
    status.dataset.state=job.state;item.append(status);
    const actions=element('div',undefined,'toolbar');
    if(job.state==='ready'&&!expired(job)){
      const open=button(job.mode==='captions'?'Review captions':'Open transcript',()=>void openResult(job,true));
      open.dataset.action='open';actions.append(open);
      if(until(job.expires_at))item.append(element('p',until(job.expires_at),'muted'));
    }
    if(['failed','interrupted'].includes(job.state))item.append(element('p',errors[job.error]||'This job did not finish. Choose the original file to try again.','muted'));
    if(job.state!=='canceling'){
      const change=button(terminal.has(job.state)?'Delete now':'Cancel job',event=>void changeJob(job,event.currentTarget),'quiet');
      change.dataset.action='change';actions.append(change);
    }
    item.append(actions);list.append(item);
  }
  history.replaceChildren(list);history.setAttribute('aria-busy','false');
  if(activeId&&action){
    const target=[...history.querySelectorAll('.job')].find(item=>item.dataset.id===activeId)?.querySelector('[data-action="'+action+'"]');
    (target||$('history-title')).focus({preventScroll:true});
  }
}
function syncExpiry() {
  clearTimeout(expiryTimer);
  if(!clock)return;
  const deadlines=[...rows,...(view?[view.job]:[])].map(j=>expiresIn(j.expires_at,clock.now,performance.now()-clock.at)).filter(x=>x!==null);
  if(deadlines.length)expiryTimer=setTimeout(()=>{
    if(view&&expired(view.job))unavailable(true);
    const remaining=rows.filter(j=>!expired(j));
    if(remaining.length!==rows.length){rows=remaining;renderRows();}
    syncExpiry();
  },Math.max(16,Math.min(2147483000,...deadlines)));
}
function refresh() {
  if(!workspace||!visible)return Promise.resolve();
  if(poll)return poll;
  const token=epoch;
  const current=api('/api/jobs').then(data=>{
    if(!visible||token!==epoch)return;
    if(!Array.isArray(data?.jobs))throw new Error('Invalid jobs response.');
    if(Number.isFinite(data.server_now))clock={now:data.server_now,at:performance.now()};
    setPolicy(data);
    rows=data.jobs.filter(j=>validId(j.id)&&!expired(j));
    renderRows();
    if(view&&!rows.some(j=>j.id===view.job.id))unavailable(expired(view.job));
    syncExpiry();
    if(policy?.intake===false)msg('global-status','New uploads are paused. Existing results are still available in this browser.');
    else if(data.worker_healthy===false)msg('global-status','Processing is temporarily unavailable. Queued jobs are waiting.',true);
    else if(/^(New uploads|Processing|Connection interrupted)/.test($('global-status').textContent))msg('global-status');
  }).catch(error=>{
    if(token===epoch&&error.code!=='workspace_changed')msg('global-status','Connection interrupted. Any visible job status may be out of date.',true);
  }).finally(()=>{if(poll===current)poll=null;});
  poll=current;return poll;
}
function ask(title,copy,label,trigger) {
  const dialog=$('confirm-dialog');
  if(dialog.open)return Promise.resolve(false);
  $('dialog-title').textContent=title;$('dialog-copy').textContent=copy;$('dialog-yes').textContent=label;
  dialog.setAttribute('aria-labelledby','dialog-title');dialog.setAttribute('aria-describedby','dialog-copy');
  dialog.returnValue='no';dialog.showModal();
  return new Promise(resolve=>dialog.addEventListener('close',()=>{
    trigger?.focus({preventScroll:true});resolve(dialog.returnValue==='yes');
  },{once:true}));
}
async function changeJob(job,trigger) {
  const done=terminal.has(job.state), token=epoch;
  if(!await ask(done?'Delete this result?':'Cancel this job?',
    done?'Copies you already downloaded will stay on your device.':'This job may take a moment to stop.',
    done?'Delete now':'Cancel job',trigger)||token!==epoch)return;
  trigger.disabled=true;
  try {
    await api('/api/jobs/'+job.id+(done?'':'/cancel'),{method:done?'DELETE':'POST'});
    msg('global-status',done?'Job deleted.':'Cancellation requested.');
  }catch(error){
    if(token===epoch)msg('global-status',errors[error.code]||(done?'Deletion could not be confirmed.':'Cancellation could not be confirmed.'),true);
  }finally{trigger.disabled=false;await refresh();}
}
async function fingerprint(source,token) {
  const step=4*1024**2, list=new Uint8Array(Math.ceil(source.size/step)*32);
  for(let i=0,offset=0;offset<source.size;i++,offset+=step){
    if(token!==epoch)throw new HttpError(409,'workspace_changed');
    const part=await source.slice(offset,offset+step).arrayBuffer();
    list.set(new Uint8Array(await crypto.subtle.digest('SHA-256',part)),i*32);
  }
  return [...new Uint8Array(await crypto.subtle.digest('SHA-256',list))].map(x=>x.toString(16).padStart(2,'0')).join('');
}
const uploadPath=id=>'/api/uploads/'+id;
function progress(offset,size) {
  $('transfer').hidden=false;$('transfer').max=size;$('transfer').value=offset;
}
async function transfer(event) {
  event.preventDefault();
  if(busy||!workspace||allowedFile(file,policy)||!policy.intake&&!(recovering&&resume?.id))return;
  if(resume&&!recovering){msg('upload-status','Resume or discard the unfinished upload before starting a new one.',true);return;}
  busy=true;controls();
  const source=file, token=epoch, cap=policy.chunk;
  try {
    msg('upload-status','Checking the selected file.');
    if(!crypto?.subtle)throw new Error('File verification needs a secure connection.');
    const hash=await fingerprint(source,token);
    if(token!==epoch)throw new HttpError(409,'workspace_changed');
    if(recovering&&(!resume||resume.hash!==hash||resume.size!==source.size))throw new Error('That file does not match. Choose the same original file to resume.');
    const record=recovering?{...resume}:{id:null,requestId:crypto.randomUUID(),size:source.size,hash,
      language:$('language').value,captions:$('caption-mode').checked&&!$('caption-option').hidden};
    storeResume(record);recovering=true;
    const query=new URLSearchParams({name:source.name,language:record.language});
    if(record.captions){query.set('mode','captions');query.set('caption_output','original');query.set('audio_track','0');}
    let data=inspectUpload(record.id?await api(uploadPath(record.id)):
      await api('/api/uploads?'+query,{method:'POST',body:JSON.stringify({size:record.size,request_id:record.requestId}),headers:{'Content-Type':'application/json'}}),record.size,record.id);
    record.id=data.id;storeResume(record);
    msg('upload-status','Uploading. You can leave once the job is queued.');progress(data.offset,data.size);
    let recovered=false;
    while(data.state!=='finalized'&&data.offset<data.size){
      const start=data.offset,end=Math.min(start+Math.min(data.chunk_bytes,cap),data.size);
      try {
        const next=await api(uploadPath(record.id),{method:'PATCH',body:source.slice(start,end),
          headers:{'Content-Type':'application/octet-stream','Upload-Offset':String(start)}});
        data=inspectUpload(next,record.size,record.id,end);recovered=false;
      }catch(error){
        if(recovered||error.code==='workspace_changed'||error.status&&error.status<500&&!['offset_mismatch','offset_conflict'].includes(error.code))throw error;
        recovered=true;await connect();
        if(token!==epoch)throw new HttpError(409,'workspace_changed');
        data=inspectUpload(await api(uploadPath(record.id)),record.size,record.id,start);
      }
      progress(data.offset,data.size);
    }
    msg('upload-status','Finalizing the upload before queueing.');
    const final=await api(uploadPath(record.id)+'/finish',{method:'POST'});
    if(!validId(final?.id)||!(final.finished===true&&final.id===record.id&&final.job_id===record.id)&&final.upload_id!==record.id)throw new Error('Could not confirm the queued job. Resume to check saved progress.');
    storeResume(null);file=null;recovering=false;msg('upload-status','Upload complete. Your job is queued.');await refresh();
  }catch(error){
    if(token===epoch&&error.status===404&&resume?.id){
      try{
        await api('/api/jobs/'+resume.id);
        storeResume(null);file=null;recovering=false;await refresh();msg('upload-status','Your job was already queued.');
      }catch(verify){
        if(token===epoch&&verify.status===404){
          storeResume(null);file=null;recovering=false;msg('upload-status','The saved transfer is no longer available. Choose the file again to start over.',true);
        }else if(token===epoch)msg('upload-status','The saved transfer could not be checked. Try again later.',true);
      }
    }else if(token===epoch)msg('upload-status',errors[error.code]||(error instanceof HttpError||error instanceof TypeError?
      'Upload could not be confirmed. Resume or check the job list before starting over.':error.message),true);
  }finally{busy=false;$('transfer').hidden=true;controls();}
}
async function discard() {
  if(!resume||busy)return;
  const token=epoch, record=resume;
  if(!await ask('Discard this unfinished upload?','You can choose the original file again to start over.','Discard',$('discard'))||token!==epoch)return;
  busy=true;controls();
  try {
    if(record.id)await api(uploadPath(record.id),{method:'DELETE'});
    storeResume(null);file=null;recovering=false;
    msg('upload-status',record.id?'Unfinished upload discarded.':'Local recovery hint removed. Any server partial expires automatically.');
  }catch(error){
    if(token===epoch&&error.status===404){storeResume(null);file=null;recovering=false;}
    else if(token===epoch)msg('upload-status','Discard could not be confirmed. Check the history before retrying.',true);
  }finally{busy=false;controls();}
}

function unavailable(known) {
  clearResult();$('result-view').hidden=!visible;
  msg('result-status',known?'This result expired.':'This result is no longer available.',true);
}
function renderSegments() {
  if(!view?.segments)return;
  const query=$('search').value.trim().normalize('NFC').toLocaleLowerCase();
  const list=document.createDocumentFragment();
  let count=0;
  for(const segment of view.segments){
    const value=String(segment.text||'');
    if(!value.normalize('NFC').toLocaleLowerCase().includes(query))continue;
    const item=element('article',undefined,'segment');count++;
    if($('timestamps').checked)item.append(element('time',stamp(segment.start)));
    item.append(element('p',value));list.append(item);
  }
  if(!count)list.append(element('p',query?'No matches found.':'No speech was detected.','muted'));
  $('segments').replaceChildren(list);
}
function resultError(error,fallback,current) {
  if(view!==current)return;
  if(error.status===404){unavailable(expired(current.job));return;}
  if(error.code!=='workspace_changed')msg('result-status',errors[error.code]||fallback,true);
}
async function openResult(job,focus=false) {
  if(!visible||!workspace||!validId(job.id))return;
  if(focus)focusId=job.id;
  clearResult();
  const current={job,caption:null,dirty:false,saving:false,page:0};view=current;
  $('home').hidden=true;$('result-view').hidden=false;
  $('result-title').textContent=job.filename||'Result';
  $('result-kicker').textContent=job.mode==='captions'?'CAPTIONS / REVIEW':'TRANSCRIPT';
  $('result-expiry').textContent=until(job.expires_at);msg('result-status','Opening this result.');
  if(focus){$('result-title').focus();window.scrollTo(0,0);}
  if(expired(job)){unavailable(true);return;}
  syncExpiry();
  try{
    const detail=await api('/api/jobs/'+job.id);
    if(view!==current||!visible)return;
    current.job={...job,...detail};
    if(expired(current.job)||detail.state!=='ready'){unavailable(expired(current.job));return;}
    if(job.mode==='captions'){
      const draft=await api('/api/jobs/'+job.id+'/captions');
      if(view!==current||!visible)return;
      current.caption=draft;$('caption-panel').hidden=false;$('reload-cues').hidden=true;renderCues();
    }else{
      current.segments=Array.isArray(detail.result?.segments)?detail.result.segments:[];
      $('copy').disabled=!current.segments.length;$('transcript-panel').hidden=false;renderSegments();
    }
    syncExpiry();
    msg('result-status',job.mode==='captions'?(current.caption.reviewed?'Track reviewed. Ready to export.':'Review flagged cues before exporting.'):'');
  }catch(error){resultError(error,'Could not open this result. Return to jobs and try again.',current);}
}
async function back() {
  const current=view;
  if(current?.dirty&&!await ask('Leave your unsaved edits?','Edits that you did not save will be discarded.','Discard edits',$('back')))return;
  clearResult();$('result-view').hidden=true;$('home').hidden=false;
  const trigger=[...$('history-list').querySelectorAll('.job')].find(x=>x.dataset.id===focusId)?.querySelector('[data-action=open]');
  (trigger||$('history-title')).focus();focusId=null;await refresh();
}
function renderCues() {
  if(!view?.caption)return;
  const cap=view.caption, cues=Array.isArray(cap.cues)?cap.cues:[], pages=Math.max(1,Math.ceil(cues.length/20));
  view.page=Math.min(Math.max(0,view.page),pages-1);
  $('cue-page').textContent='Page '+(view.page+1)+' of '+pages;
  $('previous').disabled=view.page===0;$('next').disabled=view.page+1===pages;
  $('caption-downloads').hidden=!cap.reviewed||view.dirty;
  $('cues').replaceChildren(...cues.slice(view.page*20,(view.page+1)*20).map((cue,i)=>{
    const item=element('article',undefined,'cue'), label=element('label',undefined,'cue-label');
    const index=view.page*20+i+1;
    label.append(element('span','Cue '+index+' · '+stamp(cue.start)+' to '+stamp(cue.end)));
    const edit=element('textarea');edit.value=cue.text||'';edit.rows=3;
    edit.oninput=()=>{cue.text=edit.value;cue.choice='custom';view.dirty=true;$('caption-downloads').hidden=true;};
    label.append(edit);item.append(label);
    if(Array.isArray(cue.flags)&&cue.flags.length){
      const flagged=element('p','Needs review: '+cue.flags.map(x=>String(x).replaceAll('_',' ')).join(', '),'muted');
      const check=element('label',undefined,'check'), box=element('input');box.type='checkbox';box.checked=cue.reviewed===true;
      box.onchange=()=>{cue.reviewed=box.checked;view.dirty=true;$('caption-downloads').hidden=true;};
      check.append(box,'Mark cue '+index+' reviewed');item.append(flagged,check);
    }
    return item;
  }));
  if(!cues.length)$('cues').append(element('p','No caption cues were detected.','muted'));
}
async function saveCues(reviewed) {
  const current=view;
  if(!current?.caption||current.saving)return;
  const fields=['id','start','end','kind','language','speaker','text','choice','reviewed'];
  const cues=current.caption.cues.map(cue=>Object.fromEntries(fields.map(key=>[key,cue[key]])));
  if(reviewed&&(!cues.length||cues.some((cue,i)=>!cue.text?.trim()||current.caption.cues[i].flags?.length&&!cue.reviewed))){
    msg('result-status','Add caption text and mark each flagged cue before exporting.',true);return;
  }
  current.saving=true;$('save-cues').disabled=true;$('review-cues').disabled=true;$('cues').inert=true;
  try {
    const saved=await api('/api/jobs/'+current.job.id+'/captions',{method:'PUT',
      body:JSON.stringify({revision:current.caption.revision,cues,reviewed}),headers:{'Content-Type':'application/json'}});
    if(view!==current)return;
    current.caption=saved;current.dirty=false;$('reload-cues').hidden=true;renderCues();
    msg('result-status',saved.reviewed?'Track reviewed. Ready to export.':'Draft saved.');
  }catch(error){
    resultError(error,'Could not confirm the save. Your unsaved edits are still here if the job remains available.',current);
    if(view===current&&error.code==='caption_revision_conflict')$('reload-cues').hidden=false;
  }finally{current.saving=false;$('cues').inert=false;$('save-cues').disabled=false;$('review-cues').disabled=false;}
}
async function download(format) {
  const current=view, token=epoch, path=downloadPath(current?.job,format);
  if(!path||current.job.mode==='captions'&&(current.dirty||!current.caption?.reviewed))return;
  try {
    const detail=await api('/api/jobs/'+current.job.id);
    if(view!==current||token!==epoch||!visible)return;
    if(expired(detail)||detail.state!=='ready'){unavailable(expired(detail));return;}
    const link=element('a');link.href=path;link.download='';
    document.body.append(link);link.click();link.remove();
    msg('result-status','Download requested.');
  }catch(error){resultError(error,'Could not confirm this download. Try again from the job list.',current);}
}
function conceal() {
  visible=false;displayTicket++;$('result-view').hidden=true;$('home').hidden=true;
}
async function reveal(persisted=false) {
  const prior=view, priorEpoch=epoch;
  conceal();const ticket=displayTicket;
  if(persisted)clearResult();
  try{
    await connect();
    if(ticket!==displayTicket)return;
    visible=true;
    if(prior&&priorEpoch===epoch&&workspace){
      try{
        const row=await api('/api/jobs/'+prior.job.id);
        if(ticket!==displayTicket)return;
        if(expired(row)||row.state!=='ready'){unavailable(expired(row));await refresh();return;}
        prior.job={...prior.job,...row};
        if(persisted||(!prior.caption&&!prior.segments))await openResult(prior.job);
        else if(view===prior)$('result-view').hidden=false;
        else unavailable(false);
      }catch(error){
        if(ticket!==displayTicket)return;
        if(error.code==='workspace_changed'){$('home').hidden=false;return;}
        unavailable(expired(prior.job));
      }
    }else{clearResult();$('result-view').hidden=true;$('home').hidden=false;}
    await refresh();
  }catch(error){
    if(ticket!==displayTicket)return;
    visible=true;resetWorkspace();connectionError(error);
  }
}
$('choose').onchange=event=>{selectFiles(event.target.files);event.target.value='';};
$('resume-picker').onchange=event=>{selectFiles(event.target.files,true);event.target.value='';};
for(const type of ['dragover','dragleave','drop'])$('dropzone').addEventListener(type,event=>{
  event.preventDefault();$('dropzone').dataset.drag=String(type==='dragover'&&policy?.intake!==false);
  if(type==='drop')selectFiles(event.dataTransfer.files);
});
$('remove-file').onclick=()=>{file=null;recovering=false;msg('upload-status');controls();$('choose').focus();};
$('discard').onclick=()=>void discard();$('upload-form').onsubmit=transfer;$('back').onclick=()=>void back();
$('search').oninput=renderSegments;$('timestamps').onchange=renderSegments;
$('copy').onclick=async()=>{
  const current=view,value=current?.segments?.map(x=>x.text).join('\n');
  if(!value)return;
  try{await navigator.clipboard.writeText(value);if(view===current)msg('result-status','Transcript copied.');}
  catch{if(view===current){$('copy-fallback').hidden=false;$('copy-text').value=value;$('copy-text').select();msg('result-status','Select and copy the text manually.');}}
};
$('previous').onclick=()=>{if(view){view.page--;renderCues();}};
$('next').onclick=()=>{if(view){view.page++;renderCues();}};
$('save-cues').onclick=()=>void saveCues(false);$('review-cues').onclick=()=>void saveCues(true);
$('reload-cues').onclick=async()=>{
  const current=view;
  if(current&&(!current.dirty||await ask('Reload the server draft?','Unsaved edits will be discarded.','Reload draft',$('reload-cues')))&&view===current)await openResult(current.job);
};
$('media-picker').onchange=event=>{
  const media=event.target.files[0];resetMedia();
  if(view?.caption&&media){mediaUrl=URL.createObjectURL(media);$('local-media').src=mediaUrl;$('local-media').hidden=false;}
};
document.querySelectorAll('[data-download]').forEach(node=>node.onclick=()=>void download(node.dataset.download));
document.addEventListener('visibilitychange',()=>{if(document.hidden)conceal();else void reveal();});
window.addEventListener('pageshow',event=>{if(event.persisted)void reveal(true);});
window.addEventListener('pagehide',()=>{conceal();resetMedia();});
window.addEventListener('storage',event=>{
  if(!document.hidden&&(event.key===null||event.key?.startsWith(storageRoot)))void reveal();
});
void connect().then(refresh).catch(connectionError);
setInterval(()=>{if(!document.hidden)void refresh();},4000);
