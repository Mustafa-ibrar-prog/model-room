/**
 * Four sports sections, kept apart on purpose: player props and game predictions are different things and
 * never share a page. Plans stay reachable from the header button and the account menu.
 */
export const NAV = [
  { href: "/", label: "Home" },
  { href: "/nba-props", label: "NBA Props" },
  { href: "/nfl-props", label: "NFL Props" },
  { href: "/nba", label: "NBA" },
  { href: "/nfl", label: "NFL" },
  // Pick of the Day is paused (Moose 2026-11-30): its page and records stay at /pick-of-the-day, unlinked.
  { href: "/picks", label: "Gemini Picks" },
  { href: "/performance", label: "Performance" },
] as const;
