export interface Recipe {
  name: string;
  ingredients: string;
  directions: string;
  prep_time: string;
  cook_time: string;
  servings: string;
  notes: string;
  source_url: string;
  source: string;
  image_urls?: string[];
}

export interface ImportResult {
  recipes: Recipe[];
}

export interface SyncResult {
  success: boolean;
  name: string;
  photo_attached?: boolean;
}

export interface CategoryChild {
  name: string;
  uid: string;
}

export interface CategoryItem {
  name: string;
  uid: string;
  children: CategoryChild[];
}

export interface CategoriesResponse {
  categories: CategoryItem[];
}

export type AppState =
  | "idle"
  | "loading"
  | "selecting"
  | "preview"
  | "syncing"
  | "success"
  | "error";
