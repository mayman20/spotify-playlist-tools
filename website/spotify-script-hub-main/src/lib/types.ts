export interface ConfigField {
  name: string;
  label: string;
  type: 'select' | 'number' | 'toggle' | 'text';
  options?: string[];
  placeholder?: string;
  defaultValue?: string | number | boolean;
}

export interface Script {
  id: string;
  name: string;
  description: string;
  icon: string;
  configFields: ConfigField[];
  enabled?: boolean;
  disabledReason?: string;
}
