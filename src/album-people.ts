import type {Draft} from './model';

type Metadata = Draft['metadata'];

export function albumPersonIds(metadata: Metadata) {
  return (metadata?.personIds ?? []).map(String);
}

export function needsAlbumPersonMatch(metadata: Metadata) {
  return metadata?.personIds === undefined;
}

export function toggleAlbumPerson(metadata: Metadata, id: string, checked: boolean) {
  const ids = albumPersonIds(metadata);
  const personIds = checked ? [...ids.filter(value => value !== id), id] : ids.filter(value => value !== id);
  return {manually: metadata ? {...metadata, personIds} : {personIds}, personIds};
}
