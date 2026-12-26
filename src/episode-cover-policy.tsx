import {useCallback,useEffect,useState} from 'react';
import {Images,Layers} from 'lucide-react';
import {
  readWatermarkSettings,
  saveWatermarkSettings,
  type EpisodeCoverPolicy,
  type WatermarkConfig,
} from './watermark';

const OPTIONS: {value: EpisodeCoverPolicy; title: string; desc: string}[] = [
  {
    value: 'collection',
    title: '统一使用合集主封面（默认）',
    desc: '合集下所有分集不单独设置封面，在接收站点统一沿用合集主封面，视觉更整齐。',
  },
  {
    value: 'first_shot',
    title: '优先使用各分集第 1 张截图作分集封面',
    desc: '如果某分集填写了时间点或上传了截图，自动取该分集的第 1 张截图作为该分集封面；没有截图的分集自动回退合集主封面。',
  },
];

export function EpisodeCoverPolicyCard(props: {
  value?: EpisodeCoverPolicy;
  saving?: boolean;
  onChange?: (policy: EpisodeCoverPolicy) => void | Promise<void>;
  compact?: boolean;
}) {
  const controlled = props.value !== undefined && props.onChange !== undefined;
  const [remoteRevision, setRemoteRevision] = useState(1);
  const [remoteConfig, setRemoteConfig] = useState<WatermarkConfig | null>(null);
  const [loading, setLoading] = useState(!controlled);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    if (controlled) return;
    setLoading(true);
    setError('');
    try {
      const data = await readWatermarkSettings();
      setRemoteRevision(data.revision);
      setRemoteConfig(data.config);
    } catch (err) {
      setError((err as Error).message || '读取合集分集封面策略失败');
    } finally {
      setLoading(false);
    }
  }, [controlled]);

  useEffect(() => {
    void load();
  }, [load]);

  const current: EpisodeCoverPolicy = controlled
    ? props.value!
    : (remoteConfig?.episodeCoverPolicy ?? 'collection');
  const disabled = Boolean(props.saving || busy || loading);

  async function selectPolicy(next: EpisodeCoverPolicy) {
    if (disabled || next === current) return;
    setNotice('');
    setError('');
    if (controlled) {
      await props.onChange!(next);
      return;
    }
    if (!remoteConfig) return;
    setBusy(true);
    try {
      const saved = await saveWatermarkSettings({
        baseRevision: remoteRevision,
        config: {...remoteConfig, episodeCoverPolicy: next},
      });
      setRemoteRevision(saved.revision);
      setRemoteConfig(saved.config);
      setNotice(next === 'first_shot'
        ? '已保存：合集发布时将优先取各分集第 1 张截图作为分集封面。'
        : '已保存：合集发布时各分集统一使用合集主封面。');
    } catch (err) {
      setError((err as Error).message || '保存合集分集封面策略失败');
      void load();
    } finally {
      setBusy(false);
    }
  }

  return <section className={`panel policy-card${props.compact ? ' is-compact' : ''}`} aria-label="合集分集封面策略">
    <div className="policy-card-head">
      <div className="policy-card-title">
        <Layers size={15}/>
        <div>
          <h3>合集分集封面策略</h3>
          <small>仅作用于多集合集；单集作品始终直接使用作品主封面。</small>
        </div>
      </div>
      {loading && <small className="muted">读取中…</small>}
      {!loading && (busy || props.saving) && <small className="muted">保存中…</small>}
    </div>
    <div className="policy-options" role="radiogroup" aria-label="合集分集封面策略">
      {OPTIONS.map(opt => {
        const active = current === opt.value;
        return <label key={opt.value} className={`policy-option${active ? ' is-active' : ''}`}>
          <input type="radio" name={props.compact ? 'ep-cover-policy-compact' : 'ep-cover-policy'}
            checked={active} disabled={disabled} onChange={() => void selectPolicy(opt.value)}/>
          <span>
            <strong><Images size={13}/>{opt.title}</strong>
            <small>{opt.desc}</small>
          </span>
        </label>;
      })}
    </div>
    {notice && <p className="policy-feedback ok" role="status">{notice}</p>}
    {error && <p className="policy-feedback err" role="alert">{error}</p>}
  </section>;
}
