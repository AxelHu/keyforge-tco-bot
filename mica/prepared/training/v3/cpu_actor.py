"""Inference on one CPU actor's already validated frames and legal menus."""

import torch


class CPUActor:
    def __init__(self, model):
        if model.device.type != "cpu" or model.training:
            raise ValueError("CPU actor requires an evaluation-mode CPU policy")
        self.model = model

    def initial_memory(self):
        return self.model.initial_memory()

    def encode_frames(self, frames, memory):
        model = self.model
        if len(frames) != 1 or not len(frames[0].card_ids):
            return model.encode_frames(frames, memory)
        frame = frames[0]
        # The frozen reader already validated sizes, ranges and finite features.
        # Preserve the reference [1, cards, features] matrix shape for the linear layers.
        ids = torch.from_numpy(frame.card_ids).unsqueeze(0)
        zones = torch.from_numpy(frame.zones).unsqueeze(0)
        values = torch.from_numpy(frame.card_values).unsqueeze(0)
        cards = model.card_encoder(torch.cat((model.card_embedding(ids), model.zone_embedding(zones), values), -1))
        event = model.event_encoder(torch.cat((torch.from_numpy(frame.globals).unsqueeze(0),
                                               cards.sum(1) / ids.size(1), cards.amax(1)), -1))
        states, memory = model.memory(event.unsqueeze(0), memory)
        return states.squeeze(0), memory

    def choose(self, memory, candidates, generator, greedy=False):
        model = self.model
        values = torch.from_numpy(candidates.values).unsqueeze(0)
        sources = torch.from_numpy(candidates.source_ids).unsqueeze(0)
        targets = torch.from_numpy(candidates.target_ids).unsqueeze(0)
        actions = model.action_encoder(torch.cat((values, model.card_embedding(sources),
                                                  model.card_embedding(targets)), -1))
        states = memory[0]
        context = states.unsqueeze(1).expand_as(actions)
        logits = model.action_score(torch.cat((context, actions, context * actions), -1)).flatten()
        # Categorical normalizes its logits before converting them to sampling probabilities.
        log_probs = logits - logits.logsumexp(0)
        if greedy:
            chosen = int(logits.argmax())
        else:
            chosen = int(torch.multinomial(log_probs.softmax(0).double(), 1, generator=generator))
        return chosen, float(log_probs[chosen]), float(model.value_head(states).item())
