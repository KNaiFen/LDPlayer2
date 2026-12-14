import React, { useState } from "react";
import { parseTokenList } from "./logic";

export function TokenListField({ label, values, separator, rows, placeholder, onChange }: {
  label: string;
  values: string[];
  separator: string;
  rows?: number;
  placeholder: string;
  onChange: (values: string[]) => void;
}) {
  const [raw, setRaw] = useState<string | null>(null);
  return (
    <label className="field-line compact-field">
      {label}
      <textarea
        rows={rows}
        value={raw ?? values.join(separator)}
        placeholder={placeholder}
        onChange={(event) => {
          const text = event.target.value;
          setRaw(text);
          onChange(parseTokenList(text));
        }}
        onBlur={() => setRaw(null)}
      />
    </label>
  );
}
