/// The closed list of keyword names a violation can carry (section 8.5). A name that is not
/// here can never reach a response, so a response can never echo text from a schema or a body.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Keyword {
    Type,
    Enum,
    Const,
    MinLength,
    MaxLength,
    Pattern,
    Minimum,
    Maximum,
    ExclusiveMinimum,
    ExclusiveMaximum,
    MinItems,
    MaxItems,
    MinProperties,
    MaxProperties,
    Required,
    AdditionalProperties,
    AllOf,
    AnyOf,
    OneOf,
    /// The boolean schema `false`, reached through `properties`, `items`, `allOf`, `anyOf` or
    /// `oneOf`.
    FalseSchema,
}

impl Keyword {
    /// Every keyword, in declaration order.
    pub const ALL: [Keyword; 20] = [
        Keyword::Type,
        Keyword::Enum,
        Keyword::Const,
        Keyword::MinLength,
        Keyword::MaxLength,
        Keyword::Pattern,
        Keyword::Minimum,
        Keyword::Maximum,
        Keyword::ExclusiveMinimum,
        Keyword::ExclusiveMaximum,
        Keyword::MinItems,
        Keyword::MaxItems,
        Keyword::MinProperties,
        Keyword::MaxProperties,
        Keyword::Required,
        Keyword::AdditionalProperties,
        Keyword::AllOf,
        Keyword::AnyOf,
        Keyword::OneOf,
        Keyword::FalseSchema,
    ];

    /// The name that goes into a response, a log line and a metric label.
    pub const fn as_str(self) -> &'static str {
        match self {
            Keyword::Type => "type",
            Keyword::Enum => "enum",
            Keyword::Const => "const",
            Keyword::MinLength => "minLength",
            Keyword::MaxLength => "maxLength",
            Keyword::Pattern => "pattern",
            Keyword::Minimum => "minimum",
            Keyword::Maximum => "maximum",
            Keyword::ExclusiveMinimum => "exclusiveMinimum",
            Keyword::ExclusiveMaximum => "exclusiveMaximum",
            Keyword::MinItems => "minItems",
            Keyword::MaxItems => "maxItems",
            Keyword::MinProperties => "minProperties",
            Keyword::MaxProperties => "maxProperties",
            Keyword::Required => "required",
            Keyword::AdditionalProperties => "additionalProperties",
            Keyword::AllOf => "allOf",
            Keyword::AnyOf => "anyOf",
            Keyword::OneOf => "oneOf",
            Keyword::FalseSchema => "false",
        }
    }
}
