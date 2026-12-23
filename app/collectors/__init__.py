from .faculty import FacultyCollector
from .crossref import CrossrefCollector
from .ops_patents import OpsCollector
from .patent_pool import PatentPoolCollector
from .lens_patents import LensPatentCollector
from .lens_scholar import LensScholarCollector
from .library_patents import LibraryPatentCollector
from .openalex import OpenAlexCollector
from .park import ScienceParkCollector
from .policies import PolicyCollector
from .transfer import TransferCollector

COLLECTORS = {
    "ecnu_faculty": FacultyCollector,
    "ecnu_openalex_papers": OpenAlexCollector,
    "ecnu_crossref": CrossrefCollector,
    "ecnu_science_park": ScienceParkCollector,
    "ecnu_kjc_transfer": TransferCollector,
    "shanghai_policies": PolicyCollector,
    "ecnu_lens_patents": LensPatentCollector,
    "ecnu_library_patents": LibraryPatentCollector,
    "ecnu_lens_scholar": LensScholarCollector,
    "ecnu_ops_patents": OpsCollector,
    "ecnu_patent_pool": PatentPoolCollector,
}
