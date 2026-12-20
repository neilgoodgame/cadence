import { apiFetch, apiFetchStream } from "./client";
import type {
  Bike,
  BikeDetail,
  BikeKind,
  Component,
  ComponentType,
  ComponentTypeLimits,
  DataList,
  ServiceAction,
  ServiceRecord,
  Shoe,
  ShoeCatalogEntry,
  ShoeImportEntry,
  ShoeImportResult,
  ShoePhoto,
} from "./types";

export function listBikes(): Promise<DataList<Bike>> {
  return apiFetch<DataList<Bike>>("/v1/gear/bikes");
}

export function getBike(id: string): Promise<BikeDetail> {
  return apiFetch<BikeDetail>(`/v1/gear/bikes/${id}`);
}

export interface BikeInput {
  name: string;
  kind?: BikeKind;
  groupset?: string;
  distance_km?: number;
}

export function createBike(input: BikeInput): Promise<Bike> {
  return apiFetch<Bike>("/v1/gear/bikes", { method: "POST", body: input });
}

export function updateBike(id: string, input: Partial<BikeInput>): Promise<Bike> {
  return apiFetch<Bike>(`/v1/gear/bikes/${id}`, { method: "PATCH", body: input });
}

export function deleteBike(id: string): Promise<void> {
  return apiFetch<void>(`/v1/gear/bikes/${id}`, { method: "DELETE" });
}

/** The athlete's components, fitted or not (issue #690). The bike-detail embed
 * (getBike) only lists currently-fitted parts, so this is what feeds the "Not fitted" list. */
export function listComponents(): Promise<DataList<Component>> {
  return apiFetch<DataList<Component>>("/v1/gear/components");
}

/** Per-type suggested limits for the add-component form - prefills only, and the source of
 * truth (the frontend must not hard-code its own copy of the table, issue #690). */
export function listComponentTypes(): Promise<DataList<ComponentTypeLimits>> {
  return apiFetch<DataList<ComponentTypeLimits>>("/v1/gear/component-types");
}

/** Body for POST /v1/gear/bikes/{bikeId}/components (and POST /v1/gear/components). An unknown
 * `type` is a 400; a second one-per-type part on one bike with an overlapping window is a 409. */
export interface ComponentInput {
  name?: string;
  type?: ComponentType;
  brand?: string;
  model?: string;
  km?: number;
  limit_km?: number;
  limit_hours?: number;
  limit_days?: number;
  /** "YYYY-MM-DD"; defaults to today on the server when a bike is given. */
  installed_on?: string;
  /** Only meaningful on POST /v1/gear/components - the bikes/{bikeId}/components shortcut takes
   * the bike from the path, and a body bike_id that conflicts with it is a 400. */
  bike_id?: string;
}

/** Body for PATCH /v1/gear/components/{id}. The backends treat an omitted field AND an explicit
 * null as "leave unchanged", so clearing a limit must be sent as 0 - the UI reads limit <= 0 as
 * "no limit". `installed_on` edits the current fitting's date (re-runs its totals);
 * `retired_on` closes the fitting (end of life). */
export interface ComponentUpdateInput {
  name?: string;
  type?: ComponentType;
  brand?: string;
  model?: string;
  km?: number;
  limit_km?: number;
  limit_hours?: number;
  limit_days?: number;
  installed_on?: string;
  retired_on?: string;
}

export function createComponent(bikeId: string, input: ComponentInput): Promise<Component> {
  return apiFetch<Component>(`/v1/gear/bikes/${bikeId}/components`, { method: "POST", body: input });
}

export function updateComponent(id: string, input: ComponentUpdateInput): Promise<Component> {
  return apiFetch<Component>(`/v1/gear/components/${id}`, { method: "PATCH", body: input });
}

export function deleteComponent(id: string): Promise<void> {
  return apiFetch<void>(`/v1/gear/components/${id}`, { method: "DELETE" });
}

export interface ServiceRecordInput {
  action?: ServiceAction;
  reset?: boolean;
  note?: string;
  date?: string;
}

export function serviceComponent(componentId: string, input: ServiceRecordInput): Promise<ServiceRecord> {
  return apiFetch<ServiceRecord>(`/v1/gear/components/${componentId}/service`, { method: "POST", body: input });
}

export function listShoes(): Promise<DataList<Shoe>> {
  return apiFetch<DataList<Shoe>>("/v1/gear/shoes");
}

export interface ShoeInput {
  shoe_model_version_id: string;
  colourway: string;
  name?: string;
  limit_km?: number;
  image?: string | null;
}

export function createShoe(input: ShoeInput): Promise<Shoe> {
  return apiFetch<Shoe>("/v1/gear/shoes", { method: "POST", body: input });
}

export interface ShoeUpdateInput {
  name?: string;
  limit_km?: number;
  km?: number;
  image?: string | null;
  retired?: boolean;
}

export function updateShoe(id: string, input: ShoeUpdateInput): Promise<Shoe> {
  return apiFetch<Shoe>(`/v1/gear/shoes/${id}`, { method: "PATCH", body: input });
}

export function deleteShoe(id: string): Promise<void> {
  return apiFetch<void>(`/v1/gear/shoes/${id}`, { method: "DELETE" });
}

export function importShoes(entries: ShoeImportEntry[]): Promise<ShoeImportResult> {
  return apiFetch<ShoeImportResult>("/v1/gear/shoes/import", { method: "POST", body: { entries } });
}

export function searchShoeCatalog(q: string): Promise<DataList<ShoeCatalogEntry>> {
  return apiFetch<DataList<ShoeCatalogEntry>>(`/v1/gear/shoe-catalog?q=${encodeURIComponent(q)}`);
}

export interface ShoeCatalogCreateInput {
  manufacturer: string;
  model: string;
  version?: string;
}

export function createShoeCatalogEntry(input: ShoeCatalogCreateInput): Promise<ShoeCatalogEntry> {
  return apiFetch<ShoeCatalogEntry>("/v1/gear/shoe-catalog", { method: "POST", body: input });
}

export function listShoePhotos(shoeId: string): Promise<DataList<ShoePhoto>> {
  return apiFetch<DataList<ShoePhoto>>(`/v1/gear/shoes/${shoeId}/photos`);
}

export interface ShoePhotoUploadInput {
  image: File;
  taken_on?: string;
  km?: number;
  notes?: string;
}

export function uploadShoePhoto(shoeId: string, input: ShoePhotoUploadInput): Promise<ShoePhoto> {
  const form = new FormData();
  form.append("image", input.image);
  if (input.taken_on) form.append("taken_on", input.taken_on);
  if (input.km != null) form.append("km", String(input.km));
  if (input.notes) form.append("notes", input.notes);
  return apiFetch<ShoePhoto>(`/v1/gear/shoes/${shoeId}/photos`, { method: "POST", body: form });
}

export function deleteShoePhoto(photoId: string): Promise<void> {
  return apiFetch<void>(`/v1/gear/shoe-photos/${photoId}`, { method: "DELETE" });
}

/** Shoe photos are served behind the normal Bearer-token auth like everything else in this
 * app, so a plain `<img src="...">` can't load one directly - fetch the bytes as a blob and
 * hand the caller an object URL (which it owns and must revoke when done, e.g. via
 * useEffect's cleanup). */
export async function fetchShoePhotoUrl(photoId: string): Promise<string> {
  const response = await apiFetchStream(`/v1/gear/shoe-photos/${photoId}/image`);
  const blob = await response.blob();
  return URL.createObjectURL(blob);
}
