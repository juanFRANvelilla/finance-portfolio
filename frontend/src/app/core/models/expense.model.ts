export interface ExpenseItemDetail {
  concept: string;
  amount: number;
  count: number;
}

/** ACCOUNT = extracto cuenta corriente; CARD = tarjeta de crédito */
export type ExpenseCategorySourceType = 'ACCOUNT' | 'CARD';

export type ExpenseSourceFilter = 'ALL' | ExpenseCategorySourceType;

export interface CategoryExpense {
  category: string;
  category_name: string;
  color: string;
  amount: number;
  percentage: number;
  items?: ExpenseItemDetail[];
  source_types?: ExpenseCategorySourceType[];
}

export interface MonthlyExpensesResponse {
  year: number;
  month: number;
  total_amount: number;
  categories: CategoryExpense[];
  has_expenses: boolean;
  month_has_expenses?: boolean;
  imported_months?: string[];
  imported_sources?: string[];
  skipped_months?: string[];
}
