/**
 * Owner-run Google Apps Script. No personal data or secrets are in this source.
 * Install with setup() after configuring Script Properties (see README).
 * Restricted Gmail API queries read only the owner's sent replies with our subject.
 */
const P = PropertiesService.getScriptProperties();
const MAX_PRICE = 10000000;
function setup() {
  for (const k of ['OWNER_EMAIL','BRIDGE_SECRET','AGENT_URL']) {
    if (!P.getProperty(k)) throw Error('Missing script property: '+k);
  }
  if (gmail('profile').emailAddress.toLowerCase() !== P.getProperty('OWNER_EMAIL').toLowerCase()) throw Error('OWNER_EMAIL must match the signed-in Gmail account.');
  if (P.getProperty('BRIDGE_SECRET').length < 32) throw Error('Use a stronger secret.');
  if (!/^https:\/\/[a-zA-Z0-9.-]+\.vercel\.app$/.test(P.getProperty('AGENT_URL'))) throw Error('Expected Vercel agent URL without trailing slash.');
  if (!P.getProperty('BOOK_ID')) {
    const book=SpreadsheetApp.create('Cerebro Capital — יומן פרטי');
    book.getSheets()[0].setName('State');
    book.getSheetByName('State').appendRow(['key','revision','state']);
    book.insertSheet('Mail').appendRow(['key','payload','status','timestamp']);
    book.insertSheet('Audit').appendRow(['timestamp','key','event']);
    P.setProperty('BOOK_ID',book.getId());
  }
  if (!ScriptApp.getProjectTriggers().some(t=>t.getHandlerFunction()==='processMailbox')) {
    ScriptApp.newTrigger('processMailbox').timeBased().everyMinutes(1).create();
  }
}
/** Run manually once after setup. Sends one diagnostic email only to the owner. */
function testGmail() {
  if (!P.getProperty('BOOK_ID')) throw Error('Run setup first.');
  const owner = P.getProperty('OWNER_EMAIL');
  if (!owner || gmail('profile').emailAddress.toLowerCase() !== owner.toLowerCase()) throw Error('OWNER_EMAIL must match the signed-in Gmail account.');
  const id = sendMail('TEST00-a0', {title:'בדיקת חיבור Gmail', body:'Cerebro Capital מחובר בהצלחה ל-Gmail. זוהי הודעת בדיקה בלבד; לא נבחר מוצר ולא בוצעה עסקה בזירה.'});
  const delivered = gmail('messages/'+encodeURIComponent(id)+'?format=minimal');
  if (delivered.id !== id) throw Error('Cannot verify sent message.');
  console.log('Gmail test: sent and verified in the authenticated mailbox.');
}
function jsonOut(x){return ContentService.createTextOutput(JSON.stringify(x)).setMimeType(ContentService.MimeType.JSON);}
function hex(a){return a.map(x=>('0'+((x+256)%256).toString(16)).slice(-2)).join('');}
function safeEq(a,b){if(typeof a!=='string'||typeof b!=='string'||a.length!==b.length)return false;let n=0;for(let i=0;i<a.length;i++)n|=a.charCodeAt(i)^b.charCodeAt(i);return n===0;}
function book(){return SpreadsheetApp.openById(P.getProperty('BOOK_ID'));}
function marketKey(d){
  if(!/^[A-Z0-9]{6}$/.test(d.room)||!/^a[0-9]+$/.test(d.me))throw Error('invalid market');
  return d.room+'-'+d.me;
}
function stateRow(b,k){
  const s=b.getSheetByName('State'), rows=s.getDataRange().getValues();
  for(let i=1;i<rows.length;i++)if(rows[i][0]===k)return {sheet:s,row:i+1,rev:Number(rows[i][1]),state:JSON.parse(rows[i][2])};
  return {sheet:s,row:rows.length+1,rev:0,state:{}};
}
function writeState(r,k,st){r.sheet.getRange(r.row,1,1,3).setValues([[k,r.rev+1,JSON.stringify(st)]]);}
function audit(b,k,v){b.getSheetByName('Audit').appendRow([new Date(),k,JSON.stringify(String(v).slice(0,10000))]);}
function doPost(e) {
  let lock=null;
  try {
    const body=JSON.parse(e.postData.contents), secret=P.getProperty('BRIDGE_SECRET');
    if(!secret||secret.length<32||typeof body.payload!=='string'||body.payload.length>100000
      ||!safeEq(body.signature,hex(Utilities.computeHmacSha256Signature(body.payload,secret))))return jsonOut({ok:false,error:'unauthorized'});
    const d=JSON.parse(body.payload);
    if(!Number.isInteger(d.ts)||Math.abs(Date.now()/1000-d.ts)>90||!/^\w{24}$/.test(d.nonce))return jsonOut({ok:false,error:'expired'});
    lock=LockService.getScriptLock(); if(!lock.tryLock(1500))return jsonOut({ok:false,error:'busy'});
    const cache=CacheService.getScriptCache();
    if(cache.get(d.nonce))return jsonOut({ok:false,error:'replayed'});
    cache.put(d.nonce,'used',120);
    const b=book(), k=marketKey(d), r=stateRow(b,k);
    if(d.op==='load')return jsonOut({ok:true,rev:r.rev,state:r.state});
    if(d.op==='event'){audit(b,k,d.event);return jsonOut({ok:true});}
    if(d.op==='save'){
      if(d.rev!==r.rev)return jsonOut({ok:false,error:'conflict'});
      if(!d.state||typeof d.state!=='object'||JSON.stringify(d.state).length>40000)return jsonOut({ok:false,error:'invalid state'});
      writeState(r,k,d.state);
      for(const m of (d.mails||[]).slice(0,8)){
        if(typeof m.title==='string'&&typeof m.body==='string')b.getSheetByName('Mail').appendRow([k,JSON.stringify(m),'pending',new Date()]);
      }
      for(const v of (d.events||[]).slice(0,12))audit(b,k,v);
      SpreadsheetApp.flush();return jsonOut({ok:true,rev:r.rev+1});
    }
    return jsonOut({ok:false,error:'invalid operation'});
  } catch(err){return jsonOut({ok:false,error:'bridge error'});}
  finally{if(lock&&lock.hasLock())lock.releaseLock();}
}
function gmail(path,method,payload){
  const opts={method:method||'get',headers:{Authorization:'Bearer '+ScriptApp.getOAuthToken()},muteHttpExceptions:true};
  if(payload){opts.contentType='application/json';opts.payload=JSON.stringify(payload);}
  const r=UrlFetchApp.fetch('https://gmail.googleapis.com/gmail/v1/users/me/'+path,opts);
  if(r.getResponseCode()<200||r.getResponseCode()>=300)throw Error('Gmail API: '+r.getResponseCode());
  return JSON.parse(r.getContentText());
}
function b64(s){return Utilities.base64Encode(s,Utilities.Charset.UTF_8);}
function encSubject(s){return '=?UTF-8?B?'+b64(s)+'?=';}
function escapeHTML(s){return String(s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function sendMail(k,m){
  const owner=P.getProperty('OWNER_EMAIL');
  const url=book().getUrl();
  const body=m.body+'\n\nיומן פעילות פרטי: '+url;
  const html='<div dir="rtl" style="font:16px Arial,sans-serif;background:#f4f2f8;padding:18px;color:#161625"><div style="max-width:650px;background:white;margin:auto;border:1px solid #ddd;border-radius:14px;overflow:hidden"><div style="background:#20203b;color:white;padding:20px;font-size:21px;font-weight:bold">CEREBRO CAPITAL</div><div style="white-space:pre-wrap;padding:22px;line-height:1.6">'+escapeHTML(m.body)+'</div><div style="padding:18px;background:#f5f2ff"><a href="'+escapeHTML(url)+'">פתיחת יומן הפעילות הפרטי</a> · מסחר מדומה בלבד</div></div></div>';
  const subject='CC-'+k+' | '+m.title;
  const boundary='cerebro'+Utilities.getUuid().replace(/-/g,'');
  const raw=['To: '+owner,'Subject: '+encSubject(subject),'MIME-Version: 1.0','Content-Type: multipart/alternative; boundary="'+boundary+'"','',
    '--'+boundary,'Content-Type: text/plain; charset=UTF-8','Content-Transfer-Encoding: base64','',b64(body),
    '--'+boundary,'Content-Type: text/html; charset=UTF-8','Content-Transfer-Encoding: base64','',b64(html),'--'+boundary+'--',''].join('\r\n');
  return gmail('messages/send','post',{raw:Utilities.base64EncodeWebSafe(raw,Utilities.Charset.UTF_8)}).id;
}
function header(msg,key){
  const h=(msg.payload.headers||[]).find(x=>x.name.toLowerCase()===key.toLowerCase());
  return h?h.value:'';
}
function senderAddress(s){const m=s.match(/<([^<>]+)>/);return (m?m[1]:s).trim().toLowerCase();}
function plainText(payload){
  if(payload.mimeType==='text/plain'&&payload.body&&payload.body.data)return Utilities.newBlob(Utilities.base64DecodeWebSafe(payload.body.data)).getDataAsString('UTF-8');
  for(const part of payload.parts||[]){const v=plainText(part);if(v)return v;}
  return '';
}
/** Only a message in the authenticated owner's Sent mailbox, containing a one-time
 *  code and matching the exact current state, can make a budget/approval change. */
function applyCommand(state, line) {
  const select=line.match(/^בחר\s+([A-F0-9]{16})\s+(a[0-9]+)\s+([1-9][0-9]{0,7})$/i);
  if(select){
    const s=[state.selection,...(state.selection_history||[])].find(x=>x&&x.code===select[1].toUpperCase()), p=Number(select[3]), id=select[2].toLowerCase();
    if(!s||!s.offers[id]||!Number.isInteger(p)||p<1||p>MAX_PRICE)return false;
    state.selected={id:id,item:s.offers[id].item,budget:p,selected_round:s.round};
    if(state.selection&&state.selection.code===s.code)delete state.selection;
    state.selection_history=(state.selection_history||[]).filter(x=>x.code!==s.code);
    delete state.pending_buy;delete state.negotiated_round;delete state.last_attempt;
    return true;
  }
  const approve=line.match(/^אשר\s+([A-F0-9]{16})$/i);
  if(approve){
    for(const name of ['pending_sale','pending_buy']){
      const x=state[name];
      if(x&&x.code===approve[1].toUpperCase()&&!x.approved){x.approved=true;delete x.code;return true;}
    }
  }
  return false;
}
function readReplies(b,k){
  const owner=P.getProperty('OWNER_EMAIL').toLowerCase();
  const query='in:sent from:'+owner+' to:'+owner+' subject:"CC-'+k+'" newer_than:10d';
  const cache=CacheService.getScriptCache();
  const list=gmail('messages?maxResults=50&q='+encodeURIComponent(query)).messages||[];
  for(const entry of list.reverse()){
    if(cache.get('seen-'+entry.id))continue;
    const m=gmail('messages/'+encodeURIComponent(entry.id)+'?format=full');
    if(!(m.labelIds||[]).includes('SENT')||senderAddress(header(m,'From'))!==owner||!header(m,'Subject').includes('CC-'+k))continue;
    const body=plainText(m.payload), line=body.split(/\r?\n/).map(x=>x.trim()).find(Boolean)||'';
    if(!/^(בחר|אשר)\s/.test(line)){cache.put('seen-'+entry.id,'1',21600);continue;}
    const lock=LockService.getScriptLock();if(!lock.tryLock(1000))continue;
    try {
      const r=stateRow(b,k);
      if(applyCommand(r.state,line)){
        writeState(r,k,r.state);audit(b,k,'התקבלה פקודה תקפה מחשבון Gmail: '+line.split(' ')[0]);
        SpreadsheetApp.flush();
      }
      cache.put('seen-'+entry.id,'1',21600);
    }finally{lock.releaseLock();}
  }
}
function processMailbox(){
  const b=book(), sheet=b.getSheetByName('Mail'), entries=sheet.getDataRange().getValues();
  // Work is outside A2A turn and never holds the state lock while contacting Gmail.
  for(let i=1;i<entries.length;i++){
    if(entries[i][2]!=='pending')continue;
    try{sendMail(entries[i][0],JSON.parse(entries[i][1]));sheet.getRange(i+1,3).setValue('sent');}
    catch(e){console.log('Mail delivery deferred');}
  }
  const rows=b.getSheetByName('State').getDataRange().getValues();
  for(let i=1;i<rows.length;i++){
    const k=rows[i][0];
    try {
      readReplies(b,k);
      const st=stateRow(b,k).state;
      if(!['pending_sale','pending_buy'].some(x=>st[x]&&st[x].approved===true))continue;
      const split=k.split('-');
      UrlFetchApp.fetch(P.getProperty('AGENT_URL')+'/approval-tick',{method:'post',contentType:'application/json',
        headers:{Authorization:'Bearer '+P.getProperty('BRIDGE_SECRET')},payload:JSON.stringify({room:split[0],me:split[1]}),muteHttpExceptions:true});
    }catch(e){console.log('Approval polling deferred');}
  }
}
