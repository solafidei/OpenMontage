import {
  AbsoluteFill,
  interpolate,
  spring,
  useCurrentFrame,
  useVideoConfig,
} from "remotion";

type HeroTitleProps = {
  title: string;
  subtitle?: string;
  /**
   * Title face in px. Defaults to 72, which fits roughly 19 characters per
   * line in the 1080-wide reel frame — size it down for longer titles, or
   * they are clipped at the box edge with no warning.
   */
  fontSize?: number;
  /**
   * Frames of delay between consecutive characters. Each character's opacity
   * IS its spring value, so the last one starts at `title.length * this` and
   * needs ~20 more frames to settle: past ~45 characters a title has not
   * finished animating when a 2.5s overlay ends. Lower this for a long title
   * in a short window.
   */
  staggerFrames?: number;
  /** Color of the leading accent characters and the underline. */
  accentColor?: string;
  /** Color of the remaining title characters. Pass the theme's textColor. */
  textColor?: string;
  /** Subtitle color. */
  subtitleColor?: string;
  /** Font family. Pass the theme's heading font; falls back to Space Grotesk. */
  fontFamily?: string;
  /**
   * Scrim painted behind the title so it separates from whatever is underneath.
   * Defaults to a dark wash; a light theme must pass a light one, otherwise the
   * scrim darkens the backdrop and cancels out the theme's dark text.
   */
  scrimBackground?: string;
};

const DEFAULT_SCRIM =
  "radial-gradient(ellipse at center, rgba(15,23,42,0.35) 0%, rgba(15,23,42,0.55) 100%)";

export const HeroTitle: React.FC<HeroTitleProps> = ({
  title,
  subtitle,
  fontSize = 72,
  staggerFrames = 1.2,
  accentColor = "#22D3EE",
  textColor = "#F8FAFC",
  subtitleColor = "#A78BFA",
  fontFamily = "Space Grotesk, Inter, system-ui, sans-serif",
  scrimBackground = DEFAULT_SCRIM,
}) => {
  const frame = useCurrentFrame();
  const { fps } = useVideoConfig();

  // Staggered letter-by-letter spring
  const titleChars = title.split("");
  // Group the characters into words so flexWrap breaks between words, not inside
  // them. Each char keeps its GLOBAL index, so the stagger and the accent colour
  // are identical to the per-character version — only the wrapping changes.
  const titleWords: { chars: string[]; offset: number }[] = [];
  {
    let offset = 0;
    for (const word of title.split(/(\s+)/)) {
      if (word.length > 0) titleWords.push({ chars: word.split(""), offset });
      offset += word.length;
    }
  }

  return (
    <AbsoluteFill
      style={{
        justifyContent: "center",
        alignItems: "center",
        background: scrimBackground,
      }}
    >
      <div style={{ textAlign: "center", maxWidth: "85%" }}>
        {/* Main title with per-character spring */}
        <div
          style={{
            fontSize,
            fontWeight: 800,
            fontFamily,
            lineHeight: 1.2,
            display: "flex",
            justifyContent: "center",
            flexWrap: "wrap",
            gap: 0,
          }}
        >
          {titleWords.map((word, w) => (
            <span key={w} style={{ display: "inline-flex", whiteSpace: "pre" }}>
              {word.chars.map((char, c) => {
                const i = word.offset + c;
                const delay = i * staggerFrames;
                const charSpring = spring({
                  frame: frame - delay,
                  fps,
                  config: { damping: 12, stiffness: 150 },
                });

                return (
                  <span
                    key={c}
                    style={{
                      display: "inline-block",
                      opacity: charSpring,
                      transform: `translateY(${interpolate(charSpring, [0, 1], [30, 0])}px)`,
                      color: i < 8 ? accentColor : textColor, // Accent first word
                      whiteSpace: char === " " ? "pre" : undefined,
                      minWidth: char === " " ? "0.3em" : undefined,
                    }}
                  >
                    {char}
                  </span>
                );
              })}
            </span>
          ))}
        </div>

        {/* Subtitle */}
        {subtitle && (
          <div
            style={{
              marginTop: 20,
              opacity: spring({
                frame: frame - titleChars.length * 1.2 - 5,
                fps,
                config: { damping: 20 },
              }),
              fontSize: 28,
              fontWeight: 400,
              color: subtitleColor,
              fontFamily,
              letterSpacing: "0.1em",
              textTransform: "uppercase",
            }}
          >
            {subtitle}
          </div>
        )}

        {/* Animated underline */}
        <div
          style={{
            margin: "24px auto 0",
            height: 3,
            backgroundColor: accentColor,
            borderRadius: 2,
            width: interpolate(
              spring({
                frame: frame - 15,
                fps,
                config: { damping: 15, stiffness: 60 },
              }),
              [0, 1],
              [0, 400]
            ),
          }}
        />
      </div>
    </AbsoluteFill>
  );
};
