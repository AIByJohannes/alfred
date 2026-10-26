//! A structured question suspends the same tool call until the user responds.
use async_trait::async_trait;
use cersei::tools::{PermissionLevel, Tool, ToolCategory, ToolContext, ToolResult};
use serde::Serialize;
use serde_json::{json, Value};
use std::sync::{Arc, Mutex};
use tokio::sync::oneshot;
use tokio_util::sync::CancellationToken;

#[derive(Clone, Debug, Serialize)]
pub struct Question {
    pub question_id: String,
    pub question: String,
    pub choices: Vec<String>,
}
type Pending = Option<(String, oneshot::Sender<Option<String>>)>;

pub struct Clarifications {
    pending: Mutex<Pending>,
    notify: Box<dyn Fn(Question) + Send + Sync>,
}

impl Clarifications {
    pub fn new(notify: impl Fn(Question) + Send + Sync + 'static) -> Arc<Self> {
        Arc::new(Self {
            pending: Mutex::new(None),
            notify: Box::new(notify),
        })
    }
    pub fn answer(&self, id: &str, answer: Option<String>) -> Result<(), String> {
        if answer
            .as_ref()
            .is_some_and(|text| text.trim().is_empty() || text.len() > 10000)
        {
            return Err("Supply an answer of 1–10000 bytes, or cancel the question".into());
        }
        let mut pending = self.pending.lock().unwrap();
        if pending.as_ref().is_none_or(|(current, _)| current != id) {
            return Err("This question is no longer pending".into());
        }
        let (_, sender) = pending.take().unwrap();
        sender.send(answer).map_err(|_| "The run has ended".into())
    }
}

pub struct AskUser {
    pub control: Arc<Clarifications>,
    pub token: CancellationToken,
}

#[async_trait]
impl Tool for AskUser {
    fn name(&self) -> &str {
        "ask_user"
    }
    fn description(&self) -> &str {
        "Ask one clarification and wait for an explicit choice or custom answer. Cancel-question supplies no answer; Stop cancels this run."
    }
    fn input_schema(&self) -> Value {
        json!({"type":"object","properties": {
        "question":{"type":"string"}, "choices":{"type":"array","items":{"type":"string"},"maxItems":10}},"required":["question"]})
    }
    fn permission_level(&self) -> PermissionLevel {
        PermissionLevel::None
    }
    fn category(&self) -> ToolCategory {
        ToolCategory::Custom
    }
    async fn execute(&self, input: Value, _: &ToolContext) -> ToolResult {
        let Some(question) = input["question"]
            .as_str()
            .filter(|text| !text.trim().is_empty() && text.len() <= 4000)
        else {
            return ToolResult::error(
                "ask_user requires a non-empty question of at most 4000 bytes",
            );
        };
        let choices = match input.get("choices") {
            None => Vec::new(),
            Some(Value::Array(values)) if values.len() <= 10 => {
                let Some(strings) = values
                    .iter()
                    .map(|value| {
                        value
                            .as_str()
                            .filter(|text| !text.trim().is_empty() && text.len() <= 500)
                            .map(String::from)
                    })
                    .collect::<Option<Vec<_>>>()
                else {
                    return ToolResult::error("Invalid clarification choices");
                };
                strings
            }
            _ => return ToolResult::error("Use at most ten text choices"),
        };
        let id = uuid::Uuid::new_v4().to_string();
        let (sender, receiver) = oneshot::channel();
        {
            let mut pending = self.control.pending.lock().unwrap();
            if pending.is_some() {
                return ToolResult::error("A clarification is already pending");
            }
            *pending = Some((id.clone(), sender));
        }
        (self.control.notify)(Question {
            question_id: id.clone(),
            question: question.into(),
            choices,
        });
        let answer = tokio::select! {
            _ = self.token.cancelled() => {
                self.control.pending.lock().unwrap().take();
                return ToolResult::error("Run cancelled; no answer supplied");
            }
            answer = receiver => answer,
        };
        match answer {
            Ok(answer) => ToolResult::success(
                json!({"question_id":id,"cancelled":answer.is_none(),"answer":answer}).to_string(),
            ),
            Err(_) => ToolResult::error("Question closed without an answer"),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stale_or_empty_answers_never_resolve_a_question() {
        let control = Clarifications::new(|_| {});
        let (sender, mut receiver) = oneshot::channel();
        *control.pending.lock().unwrap() = Some(("q".into(), sender));
        assert!(control.answer("stale", Some("yes".into())).is_err());
        assert!(control.answer("q", Some(" ".into())).is_err());
        assert!(receiver.try_recv().is_err());
        control.answer("q", Some("exact answer".into())).unwrap();
        assert_eq!(receiver.try_recv().unwrap(), Some("exact answer".into()));
        assert!(control.answer("q", None).is_err());
    }
    #[test]
    fn cancelling_a_question_supplies_no_answer() {
        let control = Clarifications::new(|_| {});
        let (sender, mut receiver) = oneshot::channel();
        *control.pending.lock().unwrap() = Some(("q".into(), sender));
        control.answer("q", None).unwrap();
        assert_eq!(receiver.try_recv().unwrap(), None);
    }
}
