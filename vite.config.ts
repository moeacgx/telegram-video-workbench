import {defineConfig} from 'vite';
import type {Plugin} from 'vite';
import {execFile} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {readFile} from 'node:fs/promises';
import tailwindcss from '@tailwindcss/vite';
import {viteSingleFile} from 'vite-plugin-singlefile';

function demoFrames():Plugin{
  return {name:'workbench-demo-frames',configureServer(server){
    const helper=fileURLToPath(new URL('./server/app/frames.py',import.meta.url));
    let running=0;
    server.middlewares.use('/api/demo-frame',(req,res)=>{
      const fail=(status:number,detail:string)=>{
        res.writeHead(status,{'Content-Type':'application/json; charset=utf-8','Cache-Control':'no-store'});
        res.end(JSON.stringify({detail}));
      };
      if(!/^127\.0\.0\.1(?::\d+)?$/.test(req.headers.host??'')||req.headers['x-wvb-demo']!=='frame'){
        return fail(403,'仅本机演示页面可截图。');
      }
      if(req.method!=='POST')return fail(405,'请从编辑台提交截图时间点。');
      const {searchParams}=new URL(req.url??'/', 'http://127.0.0.1');
      const clip=searchParams.get('clip')??'';
      const ms=searchParams.get('ms')??'';
      if(!/^(ridge|cabin|river)$/.test(clip)||!/^\d{1,5}$/.test(ms)||Number(ms)>=16000){
        return fail(422,'无效的样片或截图时间点。');
      }
      if(running>=2)return fail(429,'正在生成截图，请稍后重试。');
      const source=fileURLToPath(new URL(`./src/media/${clip}.webm`,import.meta.url));
      running++;
      execFile('python',[helper,source,ms],{encoding:'buffer',timeout:20000,maxBuffer:2*1024*1024,windowsHide:true},(err,image)=>{
        running--;
        if(err)return fail(503,'本机 FFmpeg 未能生成截图，请检查 Python、FFmpeg 和时间点。');
        res.writeHead(200,{'Content-Type':'image/jpeg','Cache-Control':'no-store'});
        res.end(image);
      });
    });
  }};
}

function demoCatalog():Plugin{
  return {name:'workbench-demo-catalog',configureServer(server){
    server.middlewares.use('/api/demo-push/metadata',async(req,res)=>{
      res.setHeader('Content-Type','application/json; charset=utf-8');
      res.setHeader('Cache-Control','no-store');
      if(req.method!=='GET'){res.statusCode=405;res.end();return}
      try{
        const file=await readFile(new URL('./server/app/mock_metadata.json',import.meta.url),'utf8');
        res.end(JSON.stringify(JSON.parse(file).data));
      }catch{
        res.statusCode=502;
        res.end(JSON.stringify({detail:'本地模拟目录读取失败，请重试。'}));
      }
    });
    server.middlewares.use('/api/demo-push/bunny/collections',async(req,res)=>{
      res.setHeader('Content-Type','application/json; charset=utf-8');
      res.setHeader('Cache-Control','no-store');
      if(req.method!=='GET'){res.statusCode=405;res.end();return}
      try{
        const file=await readFile(new URL('./server/app/mock_bunny_collections.json',import.meta.url),'utf8');
        res.end(JSON.stringify({collections:JSON.parse(file)}));
      }catch{
        res.statusCode=502;
        res.end(JSON.stringify({detail:'本地 Bunny 模拟目录读取失败，请重试。'}));
      }
    });
  }};
}

export default defineConfig(({mode})=>({
  base:'./',plugins:[tailwindcss(),viteSingleFile(),demoFrames(),demoCatalog()],
  build:mode==='auth'?{emptyOutDir:false,copyPublicDir:false,rollupOptions:{input:'auth.html'}}:{},
  server:{host:'127.0.0.1'},preview:{host:'127.0.0.1'}
}));
