export const THUMBNAIL_SYNC_CHANNEL = 'wvb:telegram-thumbnails';
const ASSET_ID = /^[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12}$/i;

export type ThumbnailClearMessage = {type: 'clear'; assetId?: string};
export type ThumbnailChannel = {
  postMessage(message: unknown): void;
  addEventListener(type: 'message', listener: (event: {data: unknown}) => void): void;
  removeEventListener(type: 'message', listener: (event: {data: unknown}) => void): void;
  close(): void;
};
export type ThumbnailSync = {clear(assetId?: string): void; dispose(): void};

export function parseThumbnailSyncMessage(data: unknown): ThumbnailClearMessage | null {
  if (!data || typeof data !== 'object') return null;
  const value = data as {type?: unknown; assetId?: unknown};
  if (value.type !== 'clear') return null;
  if (value.assetId === undefined) return {type: 'clear'};
  if (typeof value.assetId !== 'string' || !ASSET_ID.test(value.assetId)) return null;
  return {type: 'clear', assetId: value.assetId};
}

function openChannel(): ThumbnailChannel | undefined {
  if (typeof BroadcastChannel === 'undefined') return undefined;
  try {
    return new BroadcastChannel(THUMBNAIL_SYNC_CHANNEL) as unknown as ThumbnailChannel;
  } catch {
    return undefined;
  }
}

/** Clear locally and tell same-origin tabs to clear too; received messages only clear locally. */
export function createThumbnailSync(
  cleanup: (assetId?: string) => void,
  createChannel: () => ThumbnailChannel | undefined = openChannel,
): ThumbnailSync {
  let channel = createChannel();
  const onMessage = (event: {data: unknown}) => {
    const message = parseThumbnailSyncMessage(event.data);
    if (message) cleanup(message.assetId);
  };
  channel?.addEventListener('message', onMessage);
  return {
    clear(assetId?: string) {
      cleanup(assetId);
      if (!channel) return;
      try {
        channel.postMessage(assetId === undefined ? {type: 'clear'} : {type: 'clear', assetId});
      } catch {
        // A closed or unavailable channel must not break local cleanup.
      }
    },
    dispose() {
      if (!channel) return;
      channel.removeEventListener('message', onMessage);
      channel.close();
      channel = undefined;
    },
  };
}
