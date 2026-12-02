const neutral = {
  50: "#fbf7ee",
  100: "#f7f1e7",
  150: "#f1e9dc",
  200: "#e4dacc",
  300: "#d2c3b1",
  400: "#786e62",
  500: "#6e6257",
  600: "#61574d",
  700: "#4b4037",
  800: "#302923",
  900: "#201c19",
  950: "#161310",
};

/** @type {import('tailwindcss').Config} */
export default {
  darkMode: "class",
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: { neutral },
      borderColor: { DEFAULT: neutral[200] },
      fontFamily: {
        sans: ["-apple-system", '"Segoe UI"', '"PingFang SC"', '"Microsoft YaHei"', "sans-serif"],
        display: ['"Segoe Print"', "KaiTi", "STKaiti", '"Microsoft YaHei"', "cursive"],
        mono: ["ui-monospace", '"Cascadia Code"', "Consolas", "monospace"],
      },
    },
  },
  plugins: [],
};
