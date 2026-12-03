const idPattern=/^[0-9a-f]{32}$/;
export const validId = value => typeof value === 'string' && idPattern.test(value);
const positive=value=>Number.isSafeInteger(value)&&value>0;

export function parsePolicy(data) {
  if (!positive(data?.max_resumable_upload_bytes)||!positive(data.upload_chunk_bytes)||
      !positive(data.max_duration_seconds)||!Array.isArray(data.allowed_extensions)||
      !data.allowed_extensions.length||!data.allowed_extensions.every(x=>/^[a-z0-9]{1,12}$/.test(x))) return null;
  return {limit:data.max_resumable_upload_bytes,chunk:data.upload_chunk_bytes,duration:data.max_duration_seconds,
    formats:data.allowed_extensions,caption:data.closed_captions===true,languages:Array.isArray(data.languages)?data.languages:[],
    intake:data.intake?.mode!=='drain'&&data.intake_enabled!==false};
}
export function allowedFile(file, policy) {
  if (!policy) return 'Uploads are not available. Refresh and try again.';
  if (!file) return 'Choose an audio or video file.';
  if (!positive(file.size)) return 'This file is empty. Choose an audio or video file.';
  if (file.size>policy.limit) return 'This file is larger than the upload limit.';
  if (!policy.formats.includes(file.name.toLowerCase().split('.').at(-1)) || !file.name.includes('.'))
    return 'This file type is not supported.';
  return '';
}
export function expiresIn(expiresAt,serverNow,elapsedMs) {
  return expiresAt===null || !Number.isFinite(expiresAt) || !Number.isFinite(serverNow) ? null :
    Math.max(0,(expiresAt-serverNow)*1000-Math.max(0,elapsedMs));
}
export function inspectUpload(data,size,id,min=0) {
  if (typeof data?.finished==='boolean')data={...data,state:data.finished?'finalized':'open'};
  if (!validId(data?.id)||(id&&id!==data.id)||data.size!==size||
      !Number.isSafeInteger(data.offset)||data.offset<min||data.offset>size||
      !positive(data.chunk_bytes)||data.chunk_bytes>64*1024**2||!['open','finalized'].includes(data.state)||
      data.state==='finalized'&&data.offset!==size)
    throw new Error('The server returned an unexpected upload state. Check your saved progress before retrying.');
  return data;
}
export function downloadPath(job, format) {
  if (!validId(job?.id)||!['txt','srt','vtt'].includes(format)||job.mode==='captions'&&format==='txt') return null;
  return '/api/jobs/'+job.id+(job.mode==='captions'?'/captions':'')+'/download/'+format;
}
export function localResume(record) {
  if (!(validId(record?.requestId)||/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/.test(record?.requestId))||
      !(record.id===null||validId(record.id))||!positive(record.size)||!/^[0-9a-f]{64}$/.test(record.hash)||
      !/^[a-z]{2,3}$|^auto$/.test(record.language)) return null;
  return {requestId:record.requestId,id:record.id,size:record.size,hash:record.hash,language:record.language,captions:record.captions===true};
}
