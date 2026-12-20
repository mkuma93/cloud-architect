"""Generate and compile a bounded Kubeflow v2 container DAG offline."""

import os
from graphlib import CycleError, TopologicalSorter
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .provisioning_agent import read_compiled_pipeline, run_offline_python

StageID = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9-]{0,61}[a-z0-9]$")]
Image = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._/@:-]{0,511}$")]
Argument = Annotated[str, StringConstraints(max_length=1024)]


class PipelineStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: StageID
    image: Image
    command: list[Argument] = Field(default_factory=list, max_length=16)
    args: list[Argument] = Field(default_factory=list, max_length=32)
    depends_on: list[StageID] = Field(default_factory=list, max_length=24)


class PipelineRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StageID
    stages: list[PipelineStage] = Field(min_length=1, max_length=24)

    @model_validator(mode="after")
    def validate_graph(self):
        ids = {stage.id for stage in self.stages}
        if len(ids) != len(self.stages):
            raise ValueError("Pipeline stage IDs must be unique.")
        if any(set(stage.depends_on) - ids for stage in self.stages):
            raise ValueError("A stage depends on an ID that does not exist.")
        try:
            tuple(TopologicalSorter({stage.id: stage.depends_on for stage in self.stages}).static_order())
        except CycleError as exc:
            raise ValueError("Pipeline dependencies must form a directed acyclic graph.") from exc
        return self


def pipeline_source(recipe: PipelineRecipe) -> str:
    task_ids = {stage.id: f"step_{index}" for index, stage in enumerate(recipe.stages)}
    lines = ["from kfp import compiler, dsl", "from pathlib import Path", ""]
    for index, stage in enumerate(recipe.stages):
        lines.extend([
            "@dsl.container_component",
            f"def component_{index}():",
            (
                "    return dsl.ContainerSpec("
                f"image={stage.image!r}, command={stage.command or None!r}, args={stage.args or None!r})"
            ),
            "",
        ])
    lines.extend([f"@dsl.pipeline(name={recipe.name!r})", "def generated_pipeline():"])
    for index, stage in enumerate(recipe.stages):
        lines.append(f"    step_{index} = component_{index}().set_display_name({stage.id!r})")
    for stage in recipe.stages:
        if stage.depends_on:
            parents = ", ".join(task_ids[key] for key in stage.depends_on)
            lines.append(f"    {task_ids[stage.id]}.after({parents})")
    lines.extend([
        "",
        "compiler.Compiler().compile(generated_pipeline, package_path='/tmp/pipeline.yaml')",
        "print(Path('/tmp/pipeline.yaml').read_text(encoding='utf-8'))",
    ])
    return "\n".join(lines) + "\n"


def compile_pipeline(recipe: PipelineRecipe) -> tuple[str, str]:
    image = os.getenv("ASSESSMENT_KFP_COMPILER_IMAGE", "cloudarchitect-kfp-compiler:2.15.2").strip()
    yaml_text = run_offline_python(pipeline_source(recipe), image, writable_tmp=True)
    return read_compiled_pipeline(yaml_text.encode("utf-8")), yaml_text
