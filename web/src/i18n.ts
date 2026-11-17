import { createContext, useContext } from 'react'

// The page speaks Ukrainian, the labs' original language, or English. labd gets the choice as
// ?lang=en and passes it on to the lab's text, its check and new psql tabs.
export type Lang = 'uk' | 'en'

export const LangContext = createContext<Lang>('uk')

export const useLang = () => useContext(LangContext)

// Picks the text in the page's language; both versions stand side by side where they are used.
export function useT() {
  const lang = useLang()
  return (uk: string, en: string) => (lang === 'en' ? en : uk)
}

// Number formatting of the language: 20 218 174 or 20,218,174.
export const locale = (lang: Lang) => (lang === 'en' ? 'en-US' : 'uk-UA')

const KEY = 'hot-table.lang'

export function storedLang(): Lang {
  try {
    return localStorage.getItem(KEY) === 'en' ? 'en' : 'uk'
  } catch {
    return 'uk'
  }
}

export function storeLang(lang: Lang) {
  try {
    localStorage.setItem(KEY, lang)
  } catch {
    // Storage is off (a private window): the choice lasts until the page reloads.
  }
}
