import {useEffect,useState} from 'react';
import {createRoot} from 'react-dom/client';
import {Clapperboard} from 'lucide-react';
import {Button} from './ui';
import {AdminForm,readSession} from './admin-auth';
import './style.css';

function AuthPage(){
  const [step,setStep]=useState<'loading'|'error'|'setup'|'login'>('loading');
  const [message,setMessage]=useState('');
  useEffect(()=>{
    if(step!=='loading')return;
    void readSession().then(session=>{
      if(session.authenticated)location.replace('/');
      else setStep(session.needsSetup?'setup':'login');
    }).catch(()=>setStep('error'));
  },[step]);
  return <main className="auth-screen"><section className="auth-card" aria-labelledby="auth-title">
    <div className="brand"><span className="logo"><Clapperboard size={18}/></span><strong>视频中转工作台</strong></div>
    <h1 id="auth-title">{step==='setup'?'创建管理员':step==='login'?'管理员登录':'连接工作台'}</h1>
    {step==='loading'?<p role="status">正在读取登录状态…</p>:step==='error'?<>
      <p role="alert">暂时无法读取登录状态，请稍后重试。</p>
      <Button onClick={()=>setStep('loading')}>重试</Button>
    </>:<>
      <p className="muted" role="status">{message||(step==='setup'?'仅可创建一名管理员。用户名最多 64 个字符，密码为 8 至 200 个字符。':'会话有效期为 12 小时。')}</p>
      <AdminForm key={step} mode={step} onDone={conflict=>{
        if(step==='login'){location.replace('/');return}
        setMessage(conflict?'管理员已创建，请登录。':'创建成功，请使用刚设置的用户名和密码登录。');
        setStep('login');
      }}/>
    </>}
  </section></main>;
}

createRoot(document.getElementById('root')!).render(<AuthPage/>);
