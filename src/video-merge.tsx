import {useCallback,useEffect,useMemo,useRef,useState} from 'react';
import {AlertCircle,ArrowDown,ArrowUp,Check,Film,GripVertical,Pencil,RotateCw,X} from 'lucide-react';
import {reorder,time,type Card} from './model';
import {TelegramThumbnail} from './telegram-thumbnail';
import {Button,Modal} from './ui';
import {
  createVideoMerge,
  dismissVideoMerge,
  listVideoMerges,
  retryVideoMerge,
  type VideoMergeJob,
} from './video-merge-api';

const CACHE_LABEL: Record<string, string> = {
  ready: '已缓存',
  missing: '未缓存（自动拉取）',
  queued: '缓存排队中',
  claimed: '缓存下载中',
  failed: '缓存待重试',
  unavailable: '缓存待核验',
};

export function VideoMergeDialog({
  open,
  onOpenChange,
  assetIds,
  cardOf,
  cacheState,
  onSubmitted,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  assetIds: string[];
  cardOf: (id: string) => Card;
  cacheState: (id: string) => string | undefined;
  onSubmitted: (job: VideoMergeJob) => void;
}) {
  const [order, setOrder] = useState<string[]>([]);
  const [title, setTitle] = useState('');
  const [dragging, setDragging] = useState('');
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const wasOpen = useRef(false);

  useEffect(() => {
    const opening = open && !wasOpen.current;
    wasOpen.current = open;
    if (!opening) return;
    setOrder(assetIds);
    const first = assetIds[0] ? cardOf(assetIds[0]).title.trim() : '';
    const base = first || '合并视频';
    setTitle(`${base}（合并 ${assetIds.length} 段）`.slice(0, 300));
    setError('');
    setSubmitting(false);
  }, [open, assetIds, cardOf]);

  const summary = useMemo(() => {
    let totalSec = 0;
    let missingDur = 0;
    let needFetch = 0;
    for (const id of order) {
      const card = cardOf(id);
      if (card.duration > 0) totalSec += card.duration;
      else missingDur += 1;
      if (cacheState(id) !== 'ready') needFetch += 1;
    }
    return {totalSec, missingDur, needFetch};
  }, [order, cardOf, cacheState]);

  const move = (from: number, to: number) => {
    if (submitting || from === to || to < 0 || to >= order.length) return;
    setOrder(prev => reorder(prev, from, to));
  };

  const remove = (idx: number) => {
    if (submitting || order.length <= 2) return;
    setOrder(prev => prev.filter((_, i) => i !== idx));
  };

  async function submit() {
    const clean = title.trim();
    if (!clean) {
      setError('请填写合并后的视频标题。');
      return;
    }
    if (order.length < 2) {
      setError('至少需要保留 2 条视频。');
      return;
    }
    setSubmitting(true);
    setError('');
    try {
      const job = await createVideoMerge(clean, order);
      onSubmitted(job);
      onOpenChange(false);
    } catch (e) {
      setError((e as Error).message || '提交合并任务失败。');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <Modal
      open={open}
      onOpenChange={next => {if (!submitting) onOpenChange(next);}}
      className="merge-dialog"
      label="合并为新视频"
      description="按顺序将所选短视频拼接为一条新视频并加入素材库。原素材保留不变。"
    >
      <div className="merge-dialog-body">
        <label className="merge-title-field">
          <span>新视频标题</span>
          <input
            value={title}
            maxLength={300}
            disabled={submitting}
            placeholder="输入合并后的视频标题"
            onChange={e => {setTitle(e.target.value); setError('');}}
          />
        </label>

        <div className="merge-list-head">
          <strong>拼接顺序（{order.length} 段）</strong>
          <small>
            {summary.totalSec > 0 ? `预估总时长 ${time(summary.totalSec * 1000)}` : '总时长待测'}
            {summary.missingDur > 0 ? `（含 ${summary.missingDur} 段未知）` : ''}
            {summary.needFetch > 0 ? ` · ${summary.needFetch} 段将自动拉取原片` : ' · 原片均已缓存'}
          </small>
        </div>

        <ol className="merge-order-list">
          {order.map((id, idx) => {
            const card = cardOf(id);
            const cache = cacheState(id);
            return (
              <li
                key={`${id}-${idx}`}
                className={`merge-order-item${dragging === `${id}-${idx}` ? ' is-dragging' : ''}`}
                draggable={!submitting}
                onDragStart={e => {
                  setDragging(`${id}-${idx}`);
                  e.dataTransfer.setData('text/plain', String(idx));
                  e.dataTransfer.effectAllowed = 'move';
                }}
                onDragOver={e => {e.preventDefault(); e.dataTransfer.dropEffect = 'move';}}
                onDrop={e => {
                  e.preventDefault();
                  const from = Number(e.dataTransfer.getData('text/plain'));
                  setDragging('');
                  if (Number.isInteger(from)) move(from, idx);
                }}
                onDragEnd={() => setDragging('')}
              >
                <span className="handle" title="拖动排序"><GripVertical size={14}/></span>
                <span className="merge-seq">{idx + 1}</span>
                <span className="merge-thumb">
                  {card.real ? <TelegramThumbnail assetId={id} size={14}/> : <Film size={14}/>}
                </span>
                <div className="merge-item-info">
                  <strong title={card.title}>{card.title}</strong>
                  <small>
                    {card.duration > 0 ? time(card.duration * 1000) : '时长未知'}
                    {cache ? ` · ${CACHE_LABEL[cache] ?? cache}` : ''}
                  </small>
                </div>
                <div className="merge-item-actions">
                  <Button type="button" className="icon" variant="ghost" disabled={submitting || idx === 0}
                    aria-label={`上移第 ${idx + 1} 段`} onClick={() => move(idx, idx - 1)}><ArrowUp size={13}/></Button>
                  <Button type="button" className="icon" variant="ghost" disabled={submitting || idx === order.length - 1}
                    aria-label={`下移第 ${idx + 1} 段`} onClick={() => move(idx, idx + 1)}><ArrowDown size={13}/></Button>
                  <Button type="button" className="icon danger" variant="ghost" disabled={submitting || order.length <= 2}
                    title={order.length <= 2 ? '至少保留 2 条视频' : '移出本次合并'}
                    aria-label={`移出第 ${idx + 1} 段`} onClick={() => remove(idx)}><X size={13}/></Button>
                </div>
              </li>
            );
          })}
        </ol>

        <p className="merge-note">
          编码与尺寸一致时自动走无损快拼；分辨率或横竖屏不一致时自动按首段画幅缩放并补黑边（不裁切画面），无音轨片段自动补静音。
        </p>

        {error && <p className="merge-error" role="alert"><AlertCircle size={14}/>{error}</p>}

        <div className="merge-dialog-foot">
          <Button type="button" variant="ghost" disabled={submitting} onClick={() => onOpenChange(false)}>取消</Button>
          <Button type="button" variant="primary" disabled={submitting || order.length < 2} onClick={submit}>
            {submitting ? '正在提交…' : `开始后台合并（${order.length} 段）`}
          </Button>
        </div>
      </div>
    </Modal>
  );
}

export function VideoMergeStatusBar({
  enabled,
  refreshKey,
  onReady,
  onEditAsset,
}: {
  enabled: boolean;
  refreshKey: number;
  onReady: () => void;
  onEditAsset: (assetId: string) => void;
}) {
  const [jobs, setJobs] = useState<VideoMergeJob[]>([]);
  const [busyId, setBusyId] = useState('');
  const [err, setErr] = useState('');
  const seenReady = useRef<Set<string>>(new Set());
  const initialized = useRef(false);
  const onReadyRef = useRef(onReady);
  onReadyRef.current = onReady;

  const load = useCallback(async (signal?: AbortSignal) => {
    try {
      const items = await listVideoMerges(signal);
      if (signal?.aborted) return;
      setErr('');
      setJobs(items);
      if (!initialized.current) {
        for (const item of items) {
          if (item.state === 'ready') seenReady.current.add(item.id);
        }
        initialized.current = true;
      } else {
        let newlyReady = false;
        for (const item of items) {
          if (item.state === 'ready' && !seenReady.current.has(item.id)) {
            seenReady.current.add(item.id);
            newlyReady = true;
          }
        }
        if (newlyReady) onReadyRef.current();
      }
    } catch {
      // Quietly ignore transient polling failures in background status strip.
    }
  }, []);

  useEffect(() => {
    if (!enabled) return;
    const ctrl = new AbortController();
    void load(ctrl.signal);
    return () => ctrl.abort();
  }, [enabled, refreshKey, load]);

  const hasActive = jobs.some(j => j.state === 'queued' || j.state === 'running');
  useEffect(() => {
    if (!enabled || !hasActive) return;
    const timer = setInterval(() => {void load();}, 3000);
    return () => clearInterval(timer);
  }, [enabled, hasActive, load]);

  if (!enabled || !jobs.length) return null;

  async function handleRetry(id: string) {
    setBusyId(id);
    setErr('');
    try {
      const updated = await retryVideoMerge(id);
      setJobs(prev => prev.map(j => (j.id === id ? updated : j)));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusyId('');
    }
  }

  async function handleDismiss(id: string) {
    setBusyId(id);
    setErr('');
    try {
      await dismissVideoMerge(id);
      setJobs(prev => prev.filter(j => j.id !== id));
    } catch (e) {
      setErr((e as Error).message);
    } finally {
      setBusyId('');
    }
  }

  return (
    <section className="merge-status-strip" aria-label="视频合并任务">
      <div className="merge-status-head">
        <strong><Film size={14}/>视频合并任务</strong>
        {err && <small className="merge-status-err" role="alert">{err}</small>}
      </div>
      <ul className="merge-status-list">
        {jobs.map(job => {
          const active = job.state === 'queued' || job.state === 'running';
          return (
            <li key={job.id} className={`merge-status-item is-${job.state}`}>
              <div className="merge-status-main">
                {active ? <i className="spinner"/> : job.state === 'ready' ? <Check size={14}/> : <AlertCircle size={14}/>}
                <strong title={job.title}>{job.title}</strong>
                <span className="merge-status-stage">
                  {job.assetIds.length} 段 · {job.state === 'failed' ? (job.error || '合并失败') : job.stage}
                </span>
              </div>
              <div className="merge-status-actions">
                {job.state === 'ready' && job.resultAssetId && (
                  <Button type="button" className="small" onClick={() => onEditAsset(job.resultAssetId!)}>
                    <Pencil size={13}/>编辑新视频
                  </Button>
                )}
                {job.state === 'failed' && (
                  <Button type="button" className="small" disabled={busyId === job.id} onClick={() => handleRetry(job.id)}>
                    <RotateCw size={13}/>重试
                  </Button>
                )}
                {!active && (
                  <Button type="button" className="small ghost" disabled={busyId === job.id} onClick={() => handleDismiss(job.id)}>
                    关闭
                  </Button>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
