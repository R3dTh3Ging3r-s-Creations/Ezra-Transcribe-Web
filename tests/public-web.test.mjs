import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {allowedFile, expiresIn, inspectUpload, downloadPath, parsePolicy, localResume} from '../public_web/model.mjs';

test('validates selected real bytes using only server caps',()=>{
  const policy = parsePolicy({allowed_extensions:['wav'],max_resumable_upload_bytes:8,max_duration_seconds:60,upload_chunk_bytes:4});
  assert.equal(allowedFile({name:'clip.WAV',size:8},policy),'');
  assert.match(allowedFile({name:'clip.wav',size:9},policy),/larger/);
  assert.match(allowedFile({name:'clip.wav.exe',size:1},policy),/supported/);
  assert.equal(parsePolicy({allowed_extensions:['wav'],max_upload_bytes:8}),null);
});
test('expiry uses server time and elapsed time; unknown is not expired',()=>{
  assert.equal(expiresIn(102,100,2000),0);
  assert.equal(expiresIn(102,100,750),1250);
  assert.equal(expiresIn(null,100,0),null);
});
test('validates upload replay state, offset, size and ID',()=>{
  const id='a'.repeat(32);
  assert.equal(inspectUpload({id,size:6,offset:6,chunk_bytes:4,state:'finalized'},6,id).state,'finalized');
  assert.throws(()=>inspectUpload({id,size:6,offset:1,chunk_bytes:4,state:'open'},6,id,2));
  assert.throws(()=>inspectUpload({id,size:6,offset:3,chunk_bytes:0,state:'open'},6,id));
});
test('download routes only admit owned UI IDs and fixed format surface',()=>{
  const id='a'.repeat(32);
  assert.equal(downloadPath({id,mode:'captions'},'vtt'),'/api/jobs/'+id+'/captions/download/vtt');
  assert.equal(downloadPath({id,mode:'captions'},'txt'),null);
  assert.equal(downloadPath({id:'../../private'},'srt'),null);
});
test('resume record does not persist filename or content',()=>{
  const safe=localResume({requestId:'a'.repeat(32),id:null,name:'private name.wav',size:4,hash:'f'.repeat(64),text:'secret',language:'auto',captions:false});
  assert.equal('name' in safe,false); assert.equal('text' in safe,false);
  assert.equal(safe.size,4);
});
test('application assets are isolated and same-origin',()=>{
  const html=readFileSync(new URL('../public_web/index.html',import.meta.url),'utf8');
  assert.match(html,/id="choose"[^>]*type="file"/); assert.match(html,/src="\/public\.js"/);
  assert.match(html,/On this browser/); assert.doesNotMatch(html,/https?:\/\/(?:cdn|fonts)\./);
});
