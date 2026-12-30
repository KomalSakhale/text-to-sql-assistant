"use strict";

// Loaded before the page is drawn, so that the chosen theme does not flash.
const savedTheme = localStorage.getItem("theme");
if (savedTheme === "light" || savedTheme === "dark") {
  document.documentElement.dataset.theme = savedTheme;
}
