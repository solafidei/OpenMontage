import React, { Fragment } from "react";
import {
  AbsoluteFill,
  Sequence,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";

// Word-level caption for TikTok-style highlight display
export interface WordCaption {
  word: string;
  startMs: number;
  endMs: number;
  // Force a page break after this word (e.g. sentence or scene boundaries).
  // Useful for CJK captions where pages should align with clause boundaries.
  pageBreakAfter?: boolean;
  // ASR per-word confidence (0-1), carried through from the transcriber.
  // Reel speech is transcribed off a mixed music track — there is no stem
  // separation — so a caption stage gates on this rather than printing
  // whatever the model guessed. Purely informational here.
  confidence?: number;
}

// "default" is the shipped look and must stay pixel-identical.
// "reel_pop" is the 9:16 short-form look: per-word scale pop, heavy stroke,
// uppercase, no pill.
export type CaptionPreset = "default" | "reel_pop";

// Fractions of the frame kept clear of caption text. A 9:16 frame needs this
// expressed proportionally: the shipped 80px bottom offset was tuned on 16:9
// and lands captions underneath Instagram's own lower UI band on a reel.
export interface CaptionSafeZone {
  // Fraction of frame height between the caption box and the bottom edge.
  bottom: number;
  // Fraction of frame width kept clear on each side.
  sides?: number;
}

// Caption MOTION, separately from the typography and layout a preset fuses in
// with it. Declared here — above PresetStyle, outside the slice the pop-pulse
// harness test evaluates — so that test keeps compiling.
export type CaptionAnimation = "none" | "fade" | "pop";

interface MotionStyle {
  entrance: boolean;       // page-level spring: opacity + 20px rise
  popScale: number;        // per-word scale impulse; 0 emits no transform
  // The gap the pop needs in order not to collide. `reel_pop`'s 0.4 was never
  // an independent typographic choice — it was tuned to survive the peak of
  // the pop — so motion carries its own floor rather than trusting whatever
  // typography it lands on.
  minWordGapRatio: number;
}

const MOTIONS: Record<CaptionAnimation, MotionStyle> = {
  none: { entrance: false, popScale: 0, minWordGapRatio: 0 },
  fade: { entrance: true, popScale: 0, minWordGapRatio: 0 },
  pop: { entrance: true, popScale: 0.16, minWordGapRatio: 0.4 },
};

// What each shipped preset already is, restated in the motion vocabulary. This
// identity is what keeps every existing render byte-identical, and it is the
// ONLY copy of this table — Python deliberately holds none.
const PRESET_MOTION: Record<CaptionPreset, CaptionAnimation> = {
  default: "fade",
  reel_pop: "pop",
};

// The preset key is resolved FIRST. An unrecognised preset from a hand-written
// props JSON has no Python guard in front of it and must still render, exactly
// as `PRESETS[preset] ?? PRESETS.default` makes it render today — indexing
// PRESET_MOTION with an unvalidated string would yield undefined on both sides
// of the ?? and throw on the first field read.
export function resolveMotion(preset: string, animation?: string): MotionStyle {
  const presetKey: CaptionPreset =
    preset in PRESETS ? (preset as CaptionPreset) : "default";
  return MOTIONS[animation as CaptionAnimation] ?? MOTIONS[PRESET_MOTION[presetKey]];
}

/**
 * The whole caption look, composed: typography and layout from the preset,
 * motion from the animation, and the one place they interact.
 *
 * Extracted from the component body so it can be EXECUTED in a test rather than
 * asserted about in a source string. Resolving these values correctly and then
 * failing to apply them is a defect no `resolveMotion` test can see.
 */
export function resolveCaptionStyle(
  preset: string,
  animation?: string,
  safeZone?: CaptionSafeZone,
): { style: PresetStyle; animateEntrance: boolean; safeZone: CaptionSafeZone | null } {
  const base = PRESETS[preset as CaptionPreset] ?? PRESETS.default;
  const motion = resolveMotion(preset, animation);
  const style: PresetStyle = {
    ...base,
    popScale: motion.popScale,
    // Motion's floor, not typography's choice: {preset: "default",
    // animation: "pop"} would otherwise put a 0.16 pop against a 0 gap and the
    // words touch at the peak. A no-op for every shipped call, since reel_pop
    // already carries 0.4.
    wordGapRatio: Math.max(base.wordGapRatio, motion.minWordGapRatio),
  };
  return { style, animateEntrance: motion.entrance, safeZone: safeZone ?? base.safeZone };
}

interface PresetStyle {
  popScale: number;        // extra scale applied to the active word
  strokeRatio: number;     // text stroke width as a fraction of fontSize
  uppercase: boolean;
  // Inter-word gap as a fraction of fontSize. `wordSeparator` alone does not
  // survive: each word is an inline-block with `white-space: nowrap`, and CSS
  // drops a trailing space at the end of such a box, so the separator renders
  // as nothing. Verified in a real 1080x1920 render. With no gap ratio the
  // separator is rendered outside the box instead (upstream #571/#613); a
  // preset that sets one uses this margin and keeps the separator inside.
  wordGapRatio: number;
  safeZone: CaptionSafeZone | null;
}

const PRESETS: Record<CaptionPreset, PresetStyle> = {
  default: {
    popScale: 0,
    strokeRatio: 0,
    uppercase: false,
    wordGapRatio: 0,
    safeZone: null,
  },
  reel_pop: {
    // Tuned on a real 10s / 26-word cut at 1080x1920: the gap has to survive
    // the peak of the pop, or the growing word touches its neighbour for the
    // two frames it is largest.
    popScale: 0.16,
    strokeRatio: 0.14,
    uppercase: true,
    wordGapRatio: 0.4,
    safeZone: { bottom: 0.18, sides: 0.08 },
  },
};

// The shipped absolute offset, used whenever no safe zone is in play.
const LEGACY_PADDING_BOTTOM = 80;

// A 10s reel is ~25-30 words, so a word holds the frame for roughly 350ms.
// The pop has to be over well inside that or every word reads as mid-animation.
// Fixing the duration in frames keeps the timing identical at 24/30/60 fps.
const POP_DURATION_FRAMES = 5;

// Scale impulse: rest -> peak -> rest across POP_DURATION_FRAMES. It is
// deliberately transient. A pop that *stays* enlarged for as long as the word
// is active grows the word about its centre and swallows the gap to its
// neighbour, which at reel font sizes reads as two words run together.
function popPulse(wordFrame: number): number {
  const t = Math.min(Math.max(wordFrame / POP_DURATION_FRAMES, 0), 1);
  return Math.sin(Math.PI * t);
}

type CaptionOverlayProps = {
  words: WordCaption[];
  // How many words to show at once in a "page"
  wordsPerPage?: number;
  fontSize?: number;
  color?: string;
  highlightColor?: string;
  backgroundColor?: string;
  fontFamily?: string;
  // Separator rendered between words. Space-delimited languages want the
  // default " "; CJK languages (no inter-word spacing) should pass "".
  wordSeparator?: string;
  // Opt-in look. Omitted or "default" renders exactly as before.
  preset?: CaptionPreset;
  // Motion, independent of the preset's typography. Omitted means "whatever
  // this preset has always rendered" — see PRESET_MOTION.
  animation?: CaptionAnimation;
  // Overrides the preset's safe zone. Applies to either preset.
  safeZone?: CaptionSafeZone;
  // Base text direction. "auto" (default) picks RTL when most words of the
  // captions are Arabic/Hebrew/Persian/Urdu. Each word is an
  // inline-block, which the bidi algorithm treats as a neutral object, so
  // without an explicit direction RTL words are laid out left-to-right and
  // the sentence reads backwards.
  direction?: "ltr" | "rtl" | "auto";
  // Distance from the bottom edge in px. Vertical shorts want captions
  // well above the platform UI (e.g. ~35% of frame height).
  // Given explicitly it wins over any safe zone; omitted, the safe zone or 80px applies.
  bottomOffset?: number;
  // Optional CSS merged over the defaults (box, text, every word, words not yet spoken) + active-word pop.
  boxStyle?: React.CSSProperties; textStyle?: React.CSSProperties;
  wordStyle?: React.CSSProperties; inactiveWordStyle?: React.CSSProperties;
  wordPop?: { scale: number; damping?: number; stiffness?: number };
};
export type CaptionProps = Partial<CaptionOverlayProps>; // for compositions to forward

const RTL_CHAR = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]/;
const LTR_CHAR = /[A-Za-z\u00C0-\u024F\u0370-\u03FF\u0400-\u04FF]/;

function detectDirection(words: WordCaption[]): "ltr" | "rtl" {
  // Count words, not first letter: Arabic captions often open with a Latin
  // brand name ("OpenMontage يحوّل ...") and must still read right-to-left.
  let rtl = 0;
  let ltr = 0;
  for (const w of words) {
    if (RTL_CHAR.test(w.word)) rtl++;
    else if (LTR_CHAR.test(w.word)) ltr++;
  }
  return rtl > ltr ? "rtl" : "ltr";
}

interface CaptionPage {
  words: WordCaption[];
  startMs: number;
  endMs: number;
}

function buildPages(words: WordCaption[], wordsPerPage: number): CaptionPage[] {
  const pages: CaptionPage[] = [];
  let pageWords: WordCaption[] = [];
  const flush = () => {
    if (pageWords.length === 0) return;
    pages.push({
      words: pageWords,
      startMs: pageWords[0].startMs,
      endMs: pageWords[pageWords.length - 1].endMs,
    });
    pageWords = [];
  };
  for (const w of words) {
    pageWords.push(w);
    if (pageWords.length >= wordsPerPage || w.pageBreakAfter) flush();
  }
  flush();
  return pages;
}

const PageRenderer: React.FC<{
  page: CaptionPage;
  fontSize: number;
  color: string;
  highlightColor: string;
  backgroundColor: string;
  fontFamily: string;
  wordSeparator: string;
  style: PresetStyle;
  safeZone: CaptionSafeZone | null;
  animateEntrance: boolean;
  direction: "ltr" | "rtl";
  bottomOffset?: number;
  look: CaptionProps;
}> = ({ page, fontSize, color, highlightColor, backgroundColor, fontFamily, wordSeparator, style, safeZone, animateEntrance, direction, bottomOffset, look }) => {
  const frame = useCurrentFrame();
  const { fps, height } = useVideoConfig();

  const currentMs = page.startMs + (frame / fps) * 1000;

  // Spring entrance
  const entrance = spring({
    frame,
    fps,
    config: { damping: 18, stiffness: 120 },
  });

  return (
    <AbsoluteFill
      style={{
        justifyContent: "flex-end",
        alignItems: "center",
        paddingBottom: bottomOffset ?? (safeZone
          ? Math.round(height * safeZone.bottom)
          : LEGACY_PADDING_BOTTOM),
      }}
    >
      <div
        dir={direction}
        style={{
          direction,
          // Both keys are OMITTED under "none" rather than written as identity
          // values: a bare transform still promotes the div to its own layer
          // and shifts rasterization, which is the same reason the per-word
          // transform is conditional below.
          ...(animateEntrance
            ? {
                opacity: entrance,
                transform: `translateY(${interpolate(entrance, [0, 1], [20, 0])}px)`,
              }
            : {}),
          backgroundColor,
          borderRadius: 12,
          padding: "14px 28px",
          // Test for presence, not truth: sides: 0 is a deliberate "full
          // width" and must not fall through to the legacy 80% default.
          maxWidth: safeZone?.sides !== undefined
            ? `${Math.round((1 - 2 * safeZone.sides) * 100)}%`
            : "80%",
          textAlign: "center",
          ...look.boxStyle,
        }}
      >
        <span
          style={{
            fontSize,
            fontWeight: 700,
            fontFamily,
            lineHeight: 1.4,
            whiteSpace: "pre-wrap",
            ...(style.uppercase ? { textTransform: "uppercase" as const } : {}),
            ...look.textStyle,
          }}
        >
          {page.words.map((w, i) => {
            const isActive = w.startMs <= currentMs && w.endMs > currentMs;
            const isPast = w.endMs <= currentMs;
            // Pop is seeded at the word's own start frame, not the page's, so
            // every word gets the same snap regardless of where it sits.
            const wordFrame =
              frame - Math.round(((w.startMs - page.startMs) / 1000) * fps);
            const pop = style.popScale ? popPulse(wordFrame) : 0;
            const callerPop = isActive && look.wordPop ? spring({ frame: Math.max(0, Math.round(((currentMs - w.startMs) / 1000) * fps)),
              fps, config: { damping: look.wordPop.damping ?? 12, stiffness: look.wordPop.stiffness ?? 220 } }) : undefined;
            const separator = i < page.words.length - 1 ? wordSeparator : "";
            return (
              <Fragment key={`${w.startMs}-${i}`}>
                <span
                  style={{
                    // Keep each word unbroken so lines wrap only at word
                    // boundaries. For space-delimited text this matches the
                    // previous behavior; for CJK it prevents mid-word breaks.
                    display: "inline-block",
                    whiteSpace: "nowrap",
                    color: isActive ? highlightColor : isPast ? color : `${color}99`,
                    transition: "none", // CSS transitions forbidden in Remotion
                    textShadow: isActive
                      ? `0 0 20px ${highlightColor}66, 0 2px 4px rgba(0,0,0,0.5)`
                      : "0 2px 4px rgba(0,0,0,0.5)",
                    // Only emitted under a popping preset — a bare scale(1) still
                    // promotes the span to its own layer and shifts rasterization.
                    ...(style.popScale
                      ? { transform: `scale(${1 + style.popScale * pop})` }
                      : {}),
                    // Not applied after the last word, and not at all when the
                    // caller cleared wordSeparator for CJK.
                    ...(style.wordGapRatio && wordSeparator && i < page.words.length - 1
                      ? { marginRight: fontSize * style.wordGapRatio }
                      : {}),
                    ...(style.strokeRatio
                      ? {
                          WebkitTextStrokeWidth: `${fontSize * style.strokeRatio}px`,
                          WebkitTextStrokeColor: "#000",
                          // Without this the stroke is centred on the glyph edge
                          // and eats half the letterform at these widths.
                          paintOrder: "stroke fill",
                        }
                      : {}),
                    // Caller styles last, so captionProps can override a preset.
                    ...look.wordStyle,
                    ...(!isActive && !isPast ? look.inactiveWordStyle : {}),
                    ...(callerPop !== undefined
                      ? { transform: `scale(${1 + (look.wordPop!.scale - 1) * callerPop})` }
                      : {}),
                  }}
                >
                  {w.word}{style.wordGapRatio ? separator : ""}
                </span>
                {/* Outside the inline-block, where CSS does not drop a trailing
                    space. A preset with its own margin keeps it inside, or the
                    two gaps would add up. */}
                {style.wordGapRatio ? "" : separator}
              </Fragment>
            );
          })}
        </span>
      </div>
    </AbsoluteFill>
  );
};

export const CaptionOverlay: React.FC<CaptionOverlayProps> = ({
  words,
  wordsPerPage = 6,
  fontSize = 42,
  color = "#F8FAFC",
  highlightColor = "#22D3EE",
  backgroundColor = "rgba(15, 23, 42, 0.75)",
  fontFamily = "Space Grotesk, Inter, system-ui, sans-serif",
  wordSeparator = " ",
  preset = "default",
  animation,
  safeZone,
  direction = "auto",
  bottomOffset,
  ...look
}) => {
  const { fps } = useVideoConfig();
  const pages = buildPages(words, wordsPerPage);
  const {
    style,
    animateEntrance,
    safeZone: resolvedSafeZone,
  } = resolveCaptionStyle(preset, animation, safeZone);
  const resolvedDirection =
    direction === "auto" ? detectDirection(words) : direction;

  return (
    <AbsoluteFill>
      {pages.map((page, i) => {
        const fromFrame = Math.round((page.startMs / 1000) * fps);
        const nextStart = Math.min(pages[i + 1]?.startMs ?? Infinity, page.endMs + 700);
        const duration = Math.max(
          1,
          Math.round(((nextStart - page.startMs) / 1000) * fps)
        );

        return (
          <Sequence key={i} from={fromFrame} durationInFrames={duration}>
            <PageRenderer
              page={page}
              fontSize={fontSize}
              color={color}
              highlightColor={highlightColor}
              backgroundColor={backgroundColor}
              fontFamily={fontFamily}
              wordSeparator={wordSeparator}
              style={style}
              safeZone={resolvedSafeZone}
              animateEntrance={animateEntrance}
              direction={resolvedDirection}
              bottomOffset={bottomOffset}
              look={look}
            />
          </Sequence>
        );
      })}
    </AbsoluteFill>
  );
};
