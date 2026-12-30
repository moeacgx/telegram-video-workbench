export type VideoMergeState = 'queued' | 'running' | 'ready' | 'failed';

export type VideoMergeJob = {
  id: string;
  title: string;
  assetIds: string[];
  state: VideoMergeState;
  stage: string;
  error: string | null;
  resultAssetId: string | null;
  createdAt: string;
  updatedAt: string;
};

async function readError(res: Response, fallback: string): Promise<string> {
  const body = await res.json().catch(() => null);
  return typeof body?.detail === 'string' && body.detail ? body.detail : fallback;
}

export async function listVideoMerges(signal?: AbortSignal): Promise<VideoMergeJob[]> {
  const res = await fetch('/api/video-merges', {cache: 'no-store', signal});
  if (!res.ok) throw Error(await readError(res, `读取合并任务失败（HTTP ${res.status}）。`));
  const body = await res.json();
  return Array.isArray(body?.items) ? body.items : [];
}

export async function createVideoMerge(title: string, assetIds: string[]): Promise<VideoMergeJob> {
  const res = await fetch('/api/video-merges', {
    method: 'POST',
    cache: 'no-store',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({title, assetIds}),
  });
  if (!res.ok) throw Error(await readError(res, `提交合并任务失败（HTTP ${res.status}）。`));
  return res.json();
}

export async function retryVideoMerge(jobId: string): Promise<VideoMergeJob> {
  const res = await fetch(`/api/video-merges/${encodeURIComponent(jobId)}/retry`, {
    method: 'POST',
    cache: 'no-store',
  });
  if (!res.ok) throw Error(await readError(res, `重试合并任务失败（HTTP ${res.status}）。`));
  return res.json();
}

export async function dismissVideoMerge(jobId: string): Promise<void> {
  const res = await fetch(`/api/video-merges/${encodeURIComponent(jobId)}`, {
    method: 'DELETE',
    cache: 'no-store',
  });
  if (!res.ok && res.status !== 404) {
    throw Error(await readError(res, `关闭记录失败（HTTP ${res.status}）。`));
  }
}
