import { useState } from 'react'
export default function App() {
 const [file,setFile]=useState<File|null>(null), [status,setStatus]=useState('Choose a COBOL source file.')
 async function upload() {
  if(!file)return
  const body=new FormData(); body.append('source',file)
  try { const r=await fetch('http://localhost:8000/api/jobs',{method:'POST',body}); setStatus(JSON.stringify(await r.json(),null,2)) }
  catch { setStatus('Backend unavailable. Start FastAPI on port 8000.') }
 }
 return <main><header><small>VERIFICATION-FIRST MODERNIZATION</small><h1>VeriShift</h1><p>Translate legacy COBOL. Test behaviour. Inspect differences.</p></header><section><h2>Start a modernization run</h2><p>Prototype scope: one small batch COBOL program.</p><input type="file" accept=".cob,.cbl" onChange={e=>setFile(e.target.files?.[0]??null)}/><button disabled={!file} onClick={upload}>Upload source</button><pre>{status}</pre></section><footer>Starter scaffold — verification pipeline is not yet implemented.</footer></main>
}
