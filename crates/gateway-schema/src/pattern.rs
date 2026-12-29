//! The meaning of a `pattern`: ECMA 262 with the `u` flag, run by the linear-time `regex`
//! engine.
//!
//! The two dialects differ in places, so `prepare` reads the pattern token by token, refuses
//! every construct that is not on the list below, and writes the accepted ones in a form the
//! engine reads with the ECMA 262 meaning. What it accepts:
//!
//! | written | meaning, and what the engine is given |
//! |---|---|
//! | a character other than `\ ^ $ . * + ? ( ) [ ] { } \|` | itself |
//! | `^`, `$`, `\|` | start, end (never a line), alternation |
//! | `.` | any character but a line terminator: `[^\n\r\x{2028}\x{2029}]` |
//! | `\d`, `\D` | `[0-9]`, `[^0-9]` |
//! | `\w`, `\W` | `[0-9A-Za-z_]`, `[^0-9A-Za-z_]` |
//! | `\s`, `\S` | the ECMA 262 white space and line terminators, and the rest |
//! | `\b`, `\B` | an ASCII word boundary and its negation (outside a class) |
//! | `\f \n \r \t \v` | the control characters |
//! | `\cA`..`\cZ`, `\ca`..`\cz` | the letter's code modulo 32 |
//! | `\0` not followed by a digit | NUL |
//! | `\xHH`, `\uHHHH`, `\u{H..}` | the code point; a surrogate pair written as two `\uHHHH` is one |
//! | `\p{V}`, `\P{V}` | a General_Category value or alias as ECMA 262 lists it, exact case |
//! | `\` before one of `^ $ \ . * + ? ( ) [ ] { } \| /`, and `-` inside a class | that character |
//! | `(..)`, `(?:..)`, `(?<name>..)` | groups; a name is `[A-Za-z_][A-Za-z0-9_]*` |
//! | `*`, `+`, `?`, `{n}`, `{n,}`, `{n,m}`, each with an optional `?` | quantifiers, only after a character, a class or a group |
//! | `[..]`, `[^..]` | classes: characters, ranges between two characters, and the escapes above (`\b` is a backspace there) |
//! | `[]`, `[^]` | nothing, and any character |
//!
//! Anything else is refused, among them: flags and any other `(?`, look-around, back-references
//! (`\1`, `\k<..>`), `[` inside a class, `&&`, `--` and `~~` inside a class, a class escape at
//! either end of a range (`[\w-.]`), a `]` or `}` outside a class, a `{` that is not a
//! quantifier, a quantifier after an assertion or another quantifier, and every other escape
//! (`\<`, `\A`, `\z`, `\a`, `\e`, `\-` outside a class, `\pL`, `\p{Greek}`, `\#`). Each of these is
//! either a syntax error with the `u` flag or read differently by the engine.
//!
//! Inside a class every character is written as `\x{..}`, so the engine never sees its own
//! class syntax (`[:alpha:]`, `&&`, `~~`), and a class escape becomes a nested class, which the
//! engine unites with the rest.
//!
//! Only `\p{..}` and `\P{..}` depend on the engine's Unicode tables, whose version can differ
//! from the backend's; a pattern that uses them gets a `PATTERN_UNICODE_CLASS` note.

/// The pattern as the engine will compile it, and what it found on the way.
pub(crate) struct Prepared {
    pub text: String,
    /// True when the pattern uses `\p{..}` or `\P{..}`.
    pub unicode_property: bool,
}

/// The pattern holds a construct outside the accepted subset of ECMA 262.
pub(crate) struct Refused;

/// `.` outside a class.
const DOT: &str = "[^\\n\\r\\x{2028}\\x{2029}]";
/// `[]` and `[^]`.
const NOTHING: &str = "[^\\x{0}-\\x{10FFFF}]";
const ANYTHING: &str = "[\\x{0}-\\x{10FFFF}]";
/// The ECMA 262 WhiteSpace and LineTerminator code points, as class members.
const SPACE_MEMBERS: &str = "\\t\\n\\x{B}\\x{C}\\r\\x{20}\\x{A0}\\x{1680}\\x{2000}-\\x{200A}\
                             \\x{2028}\\x{2029}\\x{202F}\\x{205F}\\x{3000}\\x{FEFF}";

/// The General_Category values and aliases of ECMA 262, except `Cs` and `Surrogate`: a surrogate
/// is never a character of a JSON string, and the engine refuses them.
const GENERAL_CATEGORIES: &[&str] = &[
    "C",
    "Cased_Letter",
    "Cc",
    "Cf",
    "Close_Punctuation",
    "Cn",
    "Co",
    "Combining_Mark",
    "Connector_Punctuation",
    "Control",
    "Currency_Symbol",
    "Dash_Punctuation",
    "Decimal_Number",
    "Enclosing_Mark",
    "Final_Punctuation",
    "Format",
    "Initial_Punctuation",
    "L",
    "LC",
    "Letter",
    "Letter_Number",
    "Line_Separator",
    "Ll",
    "Lm",
    "Lo",
    "Lowercase_Letter",
    "Lt",
    "Lu",
    "M",
    "Mark",
    "Math_Symbol",
    "Mc",
    "Me",
    "Mn",
    "Modifier_Letter",
    "Modifier_Symbol",
    "N",
    "Nd",
    "Nl",
    "No",
    "Nonspacing_Mark",
    "Number",
    "Open_Punctuation",
    "Other",
    "Other_Letter",
    "Other_Number",
    "Other_Punctuation",
    "Other_Symbol",
    "P",
    "Paragraph_Separator",
    "Pc",
    "Pd",
    "Pe",
    "Pf",
    "Pi",
    "Po",
    "Private_Use",
    "Ps",
    "Punctuation",
    "S",
    "Sc",
    "Separator",
    "Sk",
    "Sm",
    "So",
    "Space_Separator",
    "Spacing_Mark",
    "Symbol",
    "Titlecase_Letter",
    "Unassigned",
    "Uppercase_Letter",
    "Z",
    "Zl",
    "Zp",
    "Zs",
    "cntrl",
    "digit",
    "punct",
];

/// The characters a backslash may make literal, and inside a class also `-`.
const IDENTITY_ESCAPES: &str = "^$\\.*+?()[]{}|/";

/// One escape, as read.
enum Escape {
    /// One character.
    Char(char),
    /// A set of characters, written as a class the engine accepts alone or nested in a class.
    Set(String),
    /// `\p{..}` or `\P{..}`, written for the engine.
    Property(String),
    /// `\b` or `\B` outside a class, written for the engine.
    Assertion(&'static str),
}

pub(crate) fn prepare(pattern: &str) -> Result<Prepared, Refused> {
    let mut scan = Scan {
        chars: pattern.chars().collect(),
        at: 0,
        text: String::with_capacity(pattern.len() * 2 + 16),
        unicode_property: false,
    };
    scan.pattern()?;
    Ok(Prepared {
        text: scan.text,
        unicode_property: scan.unicode_property,
    })
}

struct Scan {
    chars: Vec<char>,
    at: usize,
    text: String,
    unicode_property: bool,
}

impl Scan {
    fn peek(&self) -> Option<char> {
        self.chars.get(self.at).copied()
    }

    fn peek_at(&self, ahead: usize) -> Option<char> {
        self.chars.get(self.at + ahead).copied()
    }

    fn next(&mut self) -> Option<char> {
        let c = self.peek()?;
        self.at += 1;
        Some(c)
    }

    /// Consumes `c` if it comes next.
    fn eat(&mut self, c: char) -> bool {
        let found = self.peek() == Some(c);
        if found {
            self.at += 1;
        }
        found
    }

    /// The whole pattern, outside any class.
    fn pattern(&mut self) -> Result<(), Refused> {
        // Whether the last token can take a quantifier, and whether it was a quantifier (which
        // one `?` may follow to make it lazy).
        let mut quantifiable = false;
        let mut quantified = false;
        while let Some(c) = self.next() {
            let after_quantifier = std::mem::replace(&mut quantified, false);
            match c {
                '\\' => match self.escape(false)? {
                    Escape::Assertion(text) => {
                        self.text.push_str(text);
                        quantifiable = false;
                    }
                    escape => {
                        self.push_escape(escape);
                        quantifiable = true;
                    }
                },
                '[' => {
                    self.class()?;
                    quantifiable = true;
                }
                '(' => {
                    self.group()?;
                    quantifiable = false;
                }
                ')' => {
                    self.text.push(')');
                    quantifiable = true;
                }
                '^' | '$' | '|' => {
                    self.text.push(c);
                    quantifiable = false;
                }
                '.' => {
                    self.text.push_str(DOT);
                    quantifiable = true;
                }
                '?' if after_quantifier => {
                    self.text.push('?');
                    quantifiable = false;
                }
                '*' | '+' | '?' | '{' => {
                    if !quantifiable {
                        return Err(Refused);
                    }
                    if c == '{' {
                        self.counted()?;
                    } else {
                        self.text.push(c);
                    }
                    quantifiable = false;
                    quantified = true;
                }
                ']' | '}' => return Err(Refused),
                other => {
                    self.text.push(other);
                    quantifiable = true;
                }
            }
        }
        Ok(())
    }

    /// After `(`: a plain group, `(?:` or `(?<name>`.
    fn group(&mut self) -> Result<(), Refused> {
        if !self.eat('?') {
            self.text.push('(');
            return Ok(());
        }
        if self.eat(':') {
            self.text.push_str("(?:");
            return Ok(());
        }
        if !self.eat('<') {
            return Err(Refused);
        }
        self.text.push_str("(?<");
        let mut first = true;
        loop {
            match self.next() {
                Some('>') if !first => break,
                Some(c)
                    if c == '_' || c.is_ascii_alphabetic() || (!first && c.is_ascii_digit()) =>
                {
                    self.text.push(c);
                }
                _ => return Err(Refused),
            }
            first = false;
        }
        self.text.push('>');
        Ok(())
    }

    /// After `{`: `n}`, `n,}` or `n,m}` with decimal digits only.
    fn counted(&mut self) -> Result<(), Refused> {
        self.text.push('{');
        self.digits()?;
        if self.eat(',') {
            self.text.push(',');
            if self.peek() != Some('}') {
                self.digits()?;
            }
        }
        if !self.eat('}') {
            return Err(Refused);
        }
        self.text.push('}');
        Ok(())
    }

    /// One or more decimal digits.
    fn digits(&mut self) -> Result<(), Refused> {
        let start = self.at;
        while let Some(d) = self.peek().filter(char::is_ascii_digit) {
            self.text.push(d);
            self.at += 1;
        }
        if self.at == start {
            return Err(Refused);
        }
        Ok(())
    }

    /// After `\`. Inside a class `\b` is a backspace and `\B` does not exist.
    fn escape(&mut self, inside: bool) -> Result<Escape, Refused> {
        let e = self.next().ok_or(Refused)?;
        let set = |s: &str| Ok(Escape::Set(s.to_string()));
        match e {
            'd' => set("[0-9]"),
            'D' => set("[^0-9]"),
            'w' => set("[0-9A-Za-z_]"),
            'W' => set("[^0-9A-Za-z_]"),
            's' => Ok(Escape::Set(format!("[{SPACE_MEMBERS}]"))),
            'S' => Ok(Escape::Set(format!("[^{SPACE_MEMBERS}]"))),
            'b' if inside => Ok(Escape::Char('\u{8}')),
            'b' => Ok(Escape::Assertion("(?-u:\\b)")),
            'B' if !inside => Ok(Escape::Assertion("(?-u:\\B)")),
            'f' => Ok(Escape::Char('\u{c}')),
            'n' => Ok(Escape::Char('\n')),
            'r' => Ok(Escape::Char('\r')),
            't' => Ok(Escape::Char('\t')),
            'v' => Ok(Escape::Char('\u{b}')),
            'c' => {
                let letter = self
                    .next()
                    .filter(char::is_ascii_alphabetic)
                    .ok_or(Refused)?;
                Ok(Escape::Char(char::from(letter as u8 % 32)))
            }
            '0' if !self.peek().is_some_and(|d| d.is_ascii_digit()) => Ok(Escape::Char('\0')),
            'x' => {
                let value = self.hex(2)?;
                Ok(Escape::Char(char::from_u32(value).ok_or(Refused)?))
            }
            'u' => self.unicode_escape().map(Escape::Char),
            'p' | 'P' => self.property(e == 'P'),
            '-' if inside => Ok(Escape::Char('-')),
            c if IDENTITY_ESCAPES.contains(c) => Ok(Escape::Char(c)),
            _ => Err(Refused),
        }
    }

    /// Exactly `count` hex digits.
    fn hex(&mut self, count: usize) -> Result<u32, Refused> {
        let mut value = 0;
        for _ in 0..count {
            let digit = self.next().and_then(|d| d.to_digit(16)).ok_or(Refused)?;
            value = value * 16 + digit;
        }
        Ok(value)
    }

    /// After `\u`: `{H..}` or `HHHH`, where a high surrogate needs a low one in a second `\u`.
    fn unicode_escape(&mut self) -> Result<char, Refused> {
        if self.eat('{') {
            let mut value: u32 = 0;
            let mut any = false;
            while let Some(digit) = self.peek().and_then(|d| d.to_digit(16)) {
                self.at += 1;
                any = true;
                value = value
                    .checked_mul(16)
                    .and_then(|v| v.checked_add(digit))
                    .ok_or(Refused)?;
            }
            if !any || !self.eat('}') {
                return Err(Refused);
            }
            return char::from_u32(value).ok_or(Refused);
        }
        let high = self.hex(4)?;
        if (0xD800..0xDC00).contains(&high)
            && self.peek() == Some('\\')
            && self.peek_at(1) == Some('u')
        {
            self.at += 2;
            let low = self.hex(4)?;
            if !(0xDC00..0xE000).contains(&low) {
                return Err(Refused);
            }
            return char::from_u32(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))
                .ok_or(Refused);
        }
        char::from_u32(high).ok_or(Refused)
    }

    /// After `\p` or `\P`: `{V}` with a General_Category value.
    fn property(&mut self, negated: bool) -> Result<Escape, Refused> {
        if !self.eat('{') {
            return Err(Refused);
        }
        let mut name = String::new();
        loop {
            match self.next() {
                Some('}') => break,
                Some(c) => name.push(c),
                None => return Err(Refused),
            }
        }
        if !GENERAL_CATEGORIES.contains(&name.as_str()) {
            return Err(Refused);
        }
        self.unicode_property = true;
        let letter = if negated { 'P' } else { 'p' };
        Ok(Escape::Property(format!("\\{letter}{{{name}}}")))
    }

    fn push_escape(&mut self, escape: Escape) {
        match escape {
            Escape::Char(c) => self.push_char(c),
            Escape::Set(text) | Escape::Property(text) => self.text.push_str(&text),
            Escape::Assertion(text) => self.text.push_str(text),
        }
    }

    /// One character as an escape the engine reads as that character and nothing else.
    fn push_char(&mut self, c: char) {
        self.text.push_str(&format!("\\x{{{:X}}}", c as u32));
    }

    /// After `[`, up to and including the closing `]`.
    fn class(&mut self) -> Result<(), Refused> {
        let negated = self.eat('^');
        if self.eat(']') {
            self.text.push_str(if negated { ANYTHING } else { NOTHING });
            return Ok(());
        }
        self.text.push('[');
        if negated {
            self.text.push('^');
        }
        loop {
            let first = self.class_atom()?;
            let Some(first) = first else {
                self.text.push(']');
                return Ok(());
            };
            // `a-b` is a range unless the `-` is the last thing in the class; `a--` is the set
            // difference of another dialect
            if self.peek() == Some('-') && self.peek_at(1) == Some('-') {
                return Err(Refused);
            }
            if self.peek() == Some('-') && !matches!(self.peek_at(1), Some(']') | None) {
                self.at += 1;
                let last = self.class_atom()?.ok_or(Refused)?;
                // a class escape at either end is an error with the `u` flag
                let (Escape::Char(a), Escape::Char(b)) = (first, last) else {
                    return Err(Refused);
                };
                self.push_char(a);
                self.text.push('-');
                self.push_char(b);
            } else {
                self.push_escape(first);
            }
        }
    }

    /// One member of a class, or `None` at the closing `]`.
    fn class_atom(&mut self) -> Result<Option<Escape>, Refused> {
        let c = self.next().ok_or(Refused)?;
        match c {
            ']' => Ok(None),
            '\\' => self.escape(true).map(Some),
            '[' => Err(Refused),
            '&' | '-' | '~' if self.peek() == Some(c) => Err(Refused),
            other => Ok(Some(Escape::Char(other))),
        }
    }
}
